"""Detached trial executor and isolation profile, against an in-memory engine.

The real-engine proof (runsc, hostile driver and SUT, network reachability, PID and
memory limits) is in test_trial_isolation_engine.py and runs in the trial-isolation
CI job.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import itertools
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.trials import contract, isolation
from bagel_mcp.sink.publish.trials import executor as executor_module
from bagel_mcp.sink.publish.trials.executor import Executor, capture_idle, classify
from bagel_mcp.sink.publish.trials.profile import TrialProfile
from test.sink.publish.trials.fake_engine import DRIVER, SOFTWARE, FakeEngine, FakePull

VECTORS = json.loads(Path(__file__).with_name("obligation_trial_v1.json").read_text())
DRIVER_SCHEMA = {
    "type": "object",
    "properties": {
        "grip_force": {"type": "number", "minimum": 0.5, "maximum": 60.25},
        "approach": {"type": "string", "enum": ["top", "side"]},
    },
    "required": ["grip_force", "approach"],
    "additionalProperties": False,
    "bagel": {"sut_port": 8080},
}
SCHEMA_TEXT = json.dumps(DRIVER_SCHEMA)
EXE = "exe_" + "e" * 32
TENANT = "tenant-test"
IDLE_JOURNAL = {"sequence": 0, "seen_revision": 0}
CEILING = {
    "wall_seconds": 3600,
    "memory_bytes": 4 * 2**30,
    "cpus": 4,
    "pids": 512,
    "tmpfs_bytes": 128 * 2**20,
    "output_files": 2000,
    "output_file_bytes": 2**30,
    "output_total_bytes": 2**31,
    "offline_grace_seconds": 300,
}


def trials_config(tmp_path: Path, **changes: object) -> dict:
    block = {
        "enabled": True,
        "driver_registry_prefixes": ["registry.example.com/robotics/sim-drivers/"],
        "software_registry_prefixes": ["registry.example.com/robotics/"],
        "runtimes": {"sut": "runsc", "driver": "runsc"},
        "scratch_host_path": str(tmp_path / "scratch"),
        "scratch_mount": str(tmp_path / "scratch"),
        "scratch_max_bytes": 2**30,
        "capture_state_directory": str(tmp_path / "capture"),
        "limits_ceiling": dict(CEILING),
        "host_cgroup_root": str(tmp_path / "cgroup"),
    }
    block.update(changes)
    return {"trials": block}


def profile_digest(
    engine: FakeEngine, profile: TrialProfile, runtime_class: str = "candidate"
) -> str:
    facts = isolation.preflight(engine)
    roles = {}
    for role, name in (
        ("sut", profile.sut_runtime_for(runtime_class)),
        ("driver", profile.driver_runtime),
    ):
        evidence = isolation.verify_runtime(name, facts, role)
        pid, memory = isolation.overheads(
            name, facts, profile.pid_overhead, profile.memory_overhead
        )
        roles[role] = {**evidence, "pid_overhead": pid, "memory_overhead": memory}
    return isolation.profile_digest(roles["sut"], roles["driver"])


def obligation(engine: FakeEngine, profile: TrialProfile, **changes: object) -> dict:
    value = copy.deepcopy(VECTORS["valid"][0]["body"])
    value.update(
        driver_image=DRIVER,
        software_image=SOFTWARE,
        param_schema_digest="sha256:"
        + contract.digest(contract.load_param_schema(SCHEMA_TEXT.encode())),
    )
    value.update(changes)
    if "isolation_profile_digest" not in changes:
        value["isolation_profile_digest"] = profile_digest(engine, profile, value["runtime_class"])
    if "approval_digest" not in changes:
        value["approval_digest"] = contract.approval_digest(value, TENANT)
    return value


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_executor(
    tmp_path: Path, engine: FakeEngine, profile: TrialProfile, stamped: list, clock: Clock
) -> Executor:
    executor = Executor(
        tmp_path / "state",
        profile,
        engine,
        owner=lambda: {"tenant_id": "t", "robot_id": "r", "installation_id": "i"},
        tenant=lambda: TENANT,
        stamp=lambda paths, owner: stamped.append((paths, owner)),
        unstamp=lambda paths: stamped.append((paths, None)),  # recorded as owner None
        chown=lambda *args: None,
        clock=clock,
        verify_scratch=lambda *args, **kwargs: None,
    )
    executor.recover()
    return executor


@pytest.fixture
def setup(tmp_path: Path):  # noqa: ANN201
    (tmp_path / "scratch").mkdir()
    (tmp_path / "capture").mkdir()
    (tmp_path / "capture" / "journal.json").write_text(json.dumps(IDLE_JOURNAL))
    profile = TrialProfile.from_config(trials_config(tmp_path))
    engine = FakeEngine(SCHEMA_TEXT)
    engine.cgroup_root = tmp_path / "cgroup"
    stamped: list = []
    clock = Clock()
    executor = make_executor(tmp_path, engine, profile, stamped, clock)
    return executor, engine, clock, stamped, tmp_path


def submit(executor: Executor, engine: FakeEngine, **changes: object) -> None:
    executor.submit(obligation(engine, executor.profile, **changes), EXE)


def run_to(executor: Executor, phase: str, limit: int = 12) -> None:
    for _ in range(limit):
        if executor.attempt(EXE)["phase"] == phase:
            return
        executor.tick()
    assert executor.attempt(EXE)["phase"] == phase


def finish(executor: Executor, limit: int = 8) -> dict:
    for _ in range(limit):
        if executor.attempt(EXE)["phase"] in ("executed", "cancelled", "rejected", "interrupted"):
            break
        executor.tick()
        thread = executor._collections.get(EXE)
        if thread:
            thread[0].join(5)
    return executor.attempt(EXE)


# --- profile -------------------------------------------------------------------------------


def test_trials_are_opt_in(tmp_path: Path) -> None:
    assert TrialProfile.from_config({}) is None
    assert TrialProfile.from_config({"trials": {"enabled": False}}) is None
    assert TrialProfile.from_config(trials_config(tmp_path)) is not None


@pytest.mark.parametrize(
    "changes",
    [
        {"runtimes": {"sut": "runc", "driver": "runc"}},  # candidate code never on runc
        {"runtimes": {"sut": "kata-runtime", "driver": "runsc"}},
        {"runtimes": {"sut": "runsc", "driver": "crun"}},
        {"runtimes": {"sut": "runsc"}},
        {"runtimes": {"sut": "runsc", "driver": "runsc", "operator_sut": "runsc"}},
        {"runtimes": ["runsc", "runc"]},
        {"sim_only": False},
        {"scratch_host_path": "relative/path"},
        {"scratch_mount": "/a/../b"},
        {"capture_state_directory": None},
        {"driver_registry_prefixes": ["registry.example.com/x@sha256:/"]},
        {"software_registry_prefixes": ["registry.example.com/x@sha256:abc"]},
        {"software_registry_prefixes": ["registry.example.com/x:latest"]},
        {"software_registry_prefixes": ["registry"]},
        {"limits_ceiling": {k: v for k, v in CEILING.items() if k != "pids"}},
        {"network_pool": "8.8.0.0/16"},
        {"network_pool": "10.0.0.0/29"},
        {"sandbox_uid": 0},
        {"sandbox_uid": 1000},
        {"sandbox_uid": 999},
        {"runtime_pid_overhead": -1},
        {"unknown": True},
    ],
)
def test_profile_refuses(tmp_path: Path, changes: dict) -> None:
    with pytest.raises(ValueError):
        TrialProfile.from_config(trials_config(tmp_path, **changes))


PIN = "registry.example.com/robotics/sim@sha256:" + "ab" * 32
PINNED_DRIVER = "registry.example.com/robotics/sim-drivers/d@sha256:" + "ab" * 32
SIM2 = "registry.example.com/robotics/sim2@sha256:" + "ab" * 32


@pytest.mark.parametrize(
    ("entry", "admitted", "refused"),
    [
        # One image, pinned: that digest only.
        (PIN, [PIN], [PIN.replace("ab", "cd"), SIM2]),
        # One repository: any digest of it, and nothing that merely starts with its name.
        (
            "registry.example.com/robotics/sim",
            [PIN, PIN.replace("ab", "cd")],
            [SIM2, "registry.example.com/robotics/sim/x@sha256:" + "ab" * 32],
        ),
    ],
)  # fmt: skip
def test_profile_can_admit_one_image_or_one_repository(
    tmp_path: Path, entry: str, admitted: list[str], refused: list[str]
) -> None:
    profile = TrialProfile.from_config(trials_config(tmp_path, software_registry_prefixes=[entry]))
    for image in admitted:
        profile.check_images({"driver_image": PINNED_DRIVER, "software_image": image})
    for image in refused:
        with pytest.raises(ValueError, match="approved"):
            profile.check_images({"driver_image": PINNED_DRIVER, "software_image": image})


# --- the state machine -----------------------------------------------------------------------


def test_happy_path_is_detached_and_collects(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    executor.tick()  # detached: the trial keeps running across ticks
    assert executor.attempt(EXE)["phase"] == "running"
    assert executor.in_flight() and not executor.accepting()
    (tmp / "scratch" / EXE / "result.json").write_text('{"ok": true}')
    engine.finish_driver(0)
    attempt = finish(executor)
    result = attempt["result"]
    assert attempt["phase"] == "executed"
    assert result["exit_class"] == "ok"
    assert result["image_verified"] is True
    assert [f["path"] for f in result["files"]] == ["result.json"]
    assert result["runtimes"]["sut"]["name"] == "runsc"
    assert result["isolation_profile_digest"].startswith("sha256:")
    assert not (tmp / "scratch" / EXE).exists()
    assert stamped and stamped[0][1]["installation_id"] == "i"
    assert not engine.containers and not engine.networks
    assert executor.accepting()


def test_create_args_pin_runtime_limits_and_profile(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "verified")
    creates = {
        a[a.index("--name") + 1]: a for a in engine.calls if a[0] == "create" and "--runtime" in a
    }
    sut = next(a for n, a in creates.items() if n.endswith("-sut"))
    driver = next(a for n, a in creates.items() if n.endswith("-driver"))
    assert sut[sut.index("--runtime") + 1] == "runsc"
    assert sut[sut.index("--user") + 1] != driver[driver.index("--user") + 1]
    limits = VECTORS["valid"][0]["body"]["limits"]
    overhead = (
        isolation.RUNSC_PID_BASE
        + isolation.RUNSC_PIDS_PER_CPU * engine.ncpu
        + isolation.RUNSC_HOST_TASKS_PER_GUEST_PID * limits["pids"]
    )  # applied at plan time; the digest carries only the formula
    for args in (sut, driver):
        assert args[args.index("--log-driver") + 1] == "none"
        assert args[args.index("--pids-limit") + 1] == str(limits["pids"] + overhead)
        assert args[args.index("--memory") + 1] == str(
            limits["memory_bytes"] + isolation.RUNSC_MEMORY_OVERHEAD
        )
        assert args[args.index("--ulimit") + 1] == f"nproc={limits['pids']}:{limits['pids']}"
        assert "--privileged" not in args
        assert not any("docker.sock" in a or "identity" in a for a in args)
    assert "--mount" not in sut  # the SUT gets no host mounts at all
    assert driver[driver.index("--add-host") + 1].startswith("sut:")
    network = next(a for a in engine.calls if a[:2] == ["network", "create"])
    assert "--internal" in network
    assert "com.docker.network.bridge.inhibit_ipv4=true" in network


def test_candidate_never_falls_back_to_runc(setup: tuple) -> None:
    executor, engine, *_ = setup
    value = obligation(engine, executor.profile)
    engine.runtimes = {"runc": {"path": "runc"}}
    executor.submit(value, EXE)
    executor.tick()
    result = executor.attempt(EXE)["result"]
    assert result["reason"] == "isolation_unverified"
    assert "runsc is not installed" in result["detail"]
    assert not any(a[0] == "pull" for a in engine.calls)


@pytest.mark.parametrize(
    ("runtime", "detail"),
    [
        ({"path": "/usr/bin/runc"}, "does not point at a runsc"),
        ({"path": "/usr/local/bin/runsc", "runtimeArgs": ["--network=host"]}, "weaken"),
        ({"path": "/usr/local/bin/runsc", "runtimeArgs": ["--TESTONLY-unsafe-nonroot"]}, "weaken"),
        ({"path": "/usr/local/bin/runsc", "runtimeArgs": ["--debug"]}, "weaken"),
        ({"path": "/usr/local/bin/runsc", "runtimeArgs": ["--strace"]}, "weaken"),
        (
            {"path": "/usr/local/bin/runsc", "runtimeArgs": ["--debug-log=/var/log/runsc/"]},
            "weaken",
        ),
    ],
)
def test_runtime_binary_and_args_are_checked(setup: tuple, runtime: dict, detail: str) -> None:
    executor, engine, *_ = setup
    value = obligation(engine, executor.profile)
    engine.runtimes = {**engine.runtimes, "runsc": runtime}
    executor.submit(value, EXE)
    executor.tick()
    assert detail in executor.attempt(EXE)["result"]["detail"]


def test_operator_class_needs_local_opt_in(tmp_path: Path) -> None:
    (tmp_path / "scratch").mkdir()
    (tmp_path / "capture").mkdir()
    (tmp_path / "capture" / "journal.json").write_text(json.dumps(IDLE_JOURNAL))
    engine = FakeEngine(SCHEMA_TEXT)
    engine.cgroup_root = tmp_path / "cgroup"
    plain = TrialProfile.from_config(trials_config(tmp_path))
    with pytest.raises(ValueError, match="operator-class"):
        obligation(engine, plain, runtime_class="operator")
    allowed = TrialProfile.from_config(
        trials_config(
            tmp_path, runtimes={"sut": "runsc", "driver": "runsc", "operator_sut": "runc"}
        )
    )
    executor = make_executor(tmp_path, engine, allowed, [], Clock())
    executor.submit(obligation(engine, allowed, runtime_class="operator"), EXE)
    run_to(executor, "verified")
    sut = next(c for n, c in engine.containers.items() if n.endswith("-sut"))
    assert sut["HostConfig"]["Runtime"] == "runc"
    assert sut["HostConfig"]["PidsLimit"] == VECTORS["valid"][0]["body"]["limits"]["pids"]


def test_isolation_profile_must_match_the_obligation(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine, isolation_profile_digest="sha256:" + "0" * 64)
    executor.tick()
    assert "isolation profile" in executor.attempt(EXE)["result"]["detail"]


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        (lambda e: setattr(e, "version", "27.0.3"), "27.1"),
        (lambda e: setattr(e, "version", "26.1.4"), "27.1"),
        (lambda e: setattr(e, "version", "garbage"), "version"),
        (lambda e: setattr(e, "components", ["Podman Engine"]), "Docker Engine"),
        (lambda e: setattr(e, "security", ["name=apparmor"]), "seccomp"),
        (lambda e: setattr(e, "ncpu", None), "CPU count"),
    ],
)
def test_engine_preflight_fails_closed(setup: tuple, change: object, detail: str) -> None:
    executor, engine, *_ = setup
    value = obligation(engine, executor.profile)
    change(engine)
    executor.submit(value, EXE)
    executor.tick()
    result = executor.attempt(EXE)["result"]
    assert result["reason"] == "isolation_unverified"
    assert detail in result["detail"]


def test_inhibit_ipv4_not_applied_fails_closed(setup: tuple) -> None:
    executor, engine, *_ = setup
    engine.network_inhibit = None
    submit(executor, engine)
    run_to(executor, "rejected")
    assert "inhibit_ipv4" in executor.attempt(EXE)["result"]["detail"]
    assert not any(a[0] == "start" for a in engine.calls)
    assert not engine.networks and not engine.containers


TAMPERING = [
    ("Runtime", lambda c: c["HostConfig"].update(Runtime="runc")),
    ("Privileged", lambda c: c["HostConfig"].update(Privileged=True)),
    ("ReadonlyRootfs", lambda c: c["HostConfig"].update(ReadonlyRootfs=False)),
    ("CapDrop", lambda c: c["HostConfig"].update(CapDrop=["NET_RAW"])),
    ("CapAdd", lambda c: c["HostConfig"].update(CapAdd=["SYS_ADMIN"])),
    ("SecurityOpt", lambda c: c["HostConfig"].update(SecurityOpt=[])),
    ("SecurityOpt", lambda c: c["HostConfig"]["SecurityOpt"].append("seccomp=unconfined")),
    ("SecurityOpt", lambda c: c["HostConfig"]["SecurityOpt"].append("systempaths=unconfined")),
    ("MaskedPaths", lambda c: c["HostConfig"].update(MaskedPaths=[])),
    ("ReadonlyPaths", lambda c: c["HostConfig"].update(ReadonlyPaths=None)),
    ("GroupAdd", lambda c: c["HostConfig"].update(GroupAdd=["docker"])),
    ("CgroupParent", lambda c: c["HostConfig"].update(CgroupParent="/elsewhere")),
    ("OomScoreAdj", lambda c: c["HostConfig"].update(OomScoreAdj=-1000)),
    ("ShmSize", lambda c: c["HostConfig"].update(ShmSize=2**30)),
    ("Ulimits", lambda c: c["HostConfig"].update(Ulimits=None)),
    ("Devices", lambda c: c["HostConfig"].update(Devices=[{"PathOnHost": "/dev/kvm"}])),
    ("DeviceRequests", lambda c: c["HostConfig"].update(DeviceRequests=[{"Count": -1}])),
    ("PidsLimit", lambda c: c["HostConfig"].update(PidsLimit=0)),
    ("Memory", lambda c: c["HostConfig"].update(Memory=0)),
    ("MemorySwap", lambda c: c["HostConfig"].update(MemorySwap=-1)),
    ("NanoCpus", lambda c: c["HostConfig"].update(NanoCpus=0)),
    ("Tmpfs", lambda c: c["HostConfig"].update(Tmpfs={"/tmp": "rw"})),  # noqa: S108
    ("LogConfig", lambda c: c["HostConfig"].update(LogConfig={"Type": "json-file"})),
    ("UsernsMode", lambda c: c["HostConfig"].update(UsernsMode="host")),
    ("CgroupnsMode", lambda c: c["HostConfig"].update(CgroupnsMode="host")),
    ("PidMode", lambda c: c["HostConfig"].update(PidMode="host")),
    ("IpcMode", lambda c: c["HostConfig"].update(IpcMode="host")),
    ("UTSMode", lambda c: c["HostConfig"].update(UTSMode="host")),
    ("Sysctls", lambda c: c["HostConfig"].update(Sysctls={})),
    ("NetworkMode", lambda c: c["HostConfig"].update(NetworkMode="host")),
    ("Dns", lambda c: c["HostConfig"].update(Dns=["8.8.8.8"])),
    ("DnsSearch", lambda c: c["HostConfig"].update(DnsSearch=[])),
    ("DnsOptions", lambda c: c["HostConfig"].update(DnsOptions=[])),
    (
        "ExtraHosts",
        lambda c: c["HostConfig"].update(ExtraHosts=["host.docker.internal:host-gateway"]),
    ),
    ("PortBindings", lambda c: c["HostConfig"].update(PortBindings={"80/tcp": [{}]})),
    ("PublishAllPorts", lambda c: c["HostConfig"].update(PublishAllPorts=True)),
    ("Binds", lambda c: c["HostConfig"].update(Binds=["/:/host"])),
    ("VolumesFrom", lambda c: c["HostConfig"].update(VolumesFrom=["other"])),
    ("RestartPolicy", lambda c: c["HostConfig"].update(RestartPolicy={"Name": "always"})),
    (
        "HostConfig.Mounts",
        lambda c: c["HostConfig"]["Mounts"].append(
            {"Type": "bind", "Source": "/var/run/docker.sock", "Target": "/s"}
        ),
    ),
    (
        "Mounts",
        lambda c: c["Mounts"].append(
            {"Type": "volume", "Name": "anon", "Destination": "/data", "RW": True}
        ),
    ),
    ("Image", lambda c: c.update(Image="sha256:" + "f" * 64)),
    ("User", lambda c: c["Config"].update(User="0:0")),
    ("Env", lambda c: c["Config"]["Env"].append("FLEET_IDENTITY=/identity")),
]


@pytest.mark.parametrize(
    ("field", "tamper"), TAMPERING, ids=[f"{i}-{t[0]}" for i, t in enumerate(TAMPERING)]
)
def test_every_inspect_field_is_enforced(setup: tuple, field: str, tamper: object) -> None:
    executor, engine, *_ = setup
    engine.tamper = tamper
    submit(executor, engine)
    run_to(executor, "rejected")
    result = executor.attempt(EXE)["result"]
    assert result["reason"] == "isolation_unverified"
    assert field in result["detail"]
    assert not any(a[0] == "start" for a in engine.calls)
    assert not engine.containers and not engine.networks


def test_tampering_between_create_and_start_is_refused(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "verified")
    engine.tamper = lambda c: c["HostConfig"].update(Runtime="runc")
    executor.tick()
    assert executor.attempt(EXE)["phase"] == "rejected"
    assert not any(a[0] == "start" for a in engine.calls)


@pytest.mark.parametrize(
    "change",
    [
        lambda e: e.images[DRIVER].update(RepoDigests=["other@sha256:" + "a" * 64]),
        lambda e: e.images[SOFTWARE]["Config"].update(Volumes={"/data": {}}),
    ],
)
def test_image_pins_and_volumes(setup: tuple, change: object) -> None:
    executor, engine, *_ = setup
    change(engine)
    submit(executor, engine)
    run_to(executor, "rejected")


def test_driver_schema_must_match_digest(setup: tuple) -> None:
    executor, engine, *_ = setup
    value = obligation(engine, executor.profile)
    other = dict(
        DRIVER_SCHEMA, properties={**DRIVER_SCHEMA["properties"], "seed": {"type": "integer"}}
    )
    engine.schema = __import__(
        "test.sink.publish.trials.fake_engine", fromlist=["schema_tar"]
    ).schema_tar(json.dumps(other))
    executor.submit(value, EXE)
    run_to(executor, "rejected")
    assert "param_schema_digest" in executor.attempt(EXE)["result"]["detail"]


def test_images_must_come_from_approved_registries(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine, driver_image="registry.example.com/robotics/pick@sha256:" + "a" * 64)
    executor.tick()
    assert "driver registry" in executor.attempt(EXE)["result"]["detail"]


def test_limits_above_ceiling_refused(setup: tuple) -> None:
    executor, engine, *_ = setup
    limits = {**VECTORS["valid"][0]["body"]["limits"], "wall_seconds": 7200}
    submit(executor, engine, limits=limits)
    executor.tick()
    assert "ceiling" in executor.attempt(EXE)["result"]["detail"]


def test_cancelled_obligation_is_not_accepted(setup: tuple) -> None:
    executor, engine, *_ = setup
    with pytest.raises(ValueError, match="cancelled"):
        submit(executor, engine, cancel=True)


# --- capture exclusion (fails closed) -----------------------------------------------------------


@pytest.mark.parametrize(
    ("journal", "allowed"),
    [
        (None, False),  # empty or auto-created directory: unknown, never idle
        ({"sequence": 3}, True),
        ({"active": {"target_id": "t", "operation": "stop"}}, True),
        ({"active": {"target_id": "t", "operation": "activate"}}, False),
        ({"active": {"target_id": "t"}}, False),
        ({"desired": {"target_id": "t", "operation": "activate"}}, False),  # activating
        ({"desired": {"target_id": "t2"}, "active": {"target_id": "t1"}}, False),  # replacing
        (
            {
                "desired": {"target_id": "t2"},
                "active": {"target_id": "t1", "operation": "stop"},
            },
            False,
        ),
        ({"desired": {"target_id": "t"}, "failed_target": "t"}, True),  # activation failed
        (
            {
                "desired": {"target_id": "t", "operation": "stop"},
                "active": {"target_id": "t", "operation": "stop"},
            },
            True,
        ),
        ("not json", False),
        ([1, 2], False),
    ],
)
def test_capture_idle(tmp_path: Path, journal: object, allowed: bool) -> None:
    if journal is not None:
        text = journal if isinstance(journal, str) else json.dumps(journal)
        (tmp_path / "journal.json").write_text(text)
    assert capture_idle(tmp_path) is allowed
    assert capture_idle(tmp_path / "missing") is False


def test_containerized_worker_requires_a_read_only_capture_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink.publish.trials import executor as module

    (tmp_path / "journal.json").write_text(json.dumps(IDLE_JOURNAL))
    monkeypatch.setattr(module.scratch, "containerized", lambda: True)
    monkeypatch.setattr(module.scratch, "own_container_id", lambda text: "c" * 64)
    monkeypatch.setattr(module.Path, "read_text", lambda self: "", raising=False)

    class Self:
        def __init__(self, rw: object) -> None:
            self.rw = rw

        def inspect(self, kind: str, name: str) -> dict:
            mounts = [] if self.rw is None else [{"Destination": str(tmp_path), "RW": self.rw}]
            return {"Mounts": mounts}

    monkeypatch.setattr(module, "load", lambda path: IDLE_JOURNAL)
    assert capture_idle(tmp_path, Self(False)) is True
    assert capture_idle(tmp_path, Self(True)) is False  # writable: not the read-only mount
    assert capture_idle(tmp_path, Self(None)) is False  # not a mount at all
    assert capture_idle(tmp_path, None) is False


def test_capture_not_installed_must_be_declared(tmp_path: Path) -> None:
    (tmp_path / "scratch").mkdir()
    engine = FakeEngine(SCHEMA_TEXT)
    engine.cgroup_root = tmp_path / "cgroup"
    profile = TrialProfile.from_config(trials_config(tmp_path, capture_installed=False))
    executor = make_executor(tmp_path, engine, profile, [], Clock())
    executor.submit(obligation(engine, profile), EXE)
    run_to(executor, "running")  # no capture state at all, by explicit operator statement


def test_capture_starting_during_a_trial_stops_it(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "capture" / "journal.json").write_text(
        json.dumps({"desired": {"target_id": "cap", "operation": "activate"}})
    )
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == "capture_active"
    assert attempt["result"]["status"] == "cancelled"
    assert not engine.containers and not engine.networks


def test_active_capture_refuses_the_trial(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    (tmp / "capture" / "journal.json").write_text(json.dumps({"active": {"operation": "activate"}}))
    submit(executor, engine)
    executor.tick()
    assert "Capture is active" in executor.attempt(EXE)["result"]["detail"]


def test_unreadable_capture_state_refuses_the_trial(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    (tmp / "capture" / "journal.json").unlink()
    (tmp / "capture").rmdir()
    submit(executor, engine)
    executor.tick()
    assert executor.attempt(EXE)["phase"] == "rejected"


def test_capture_starting_before_start_refuses(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "verified")
    (tmp / "capture" / "journal.json").write_text(json.dumps({"active": {"operation": "activate"}}))
    executor.tick()
    assert executor.attempt(EXE)["phase"] == "rejected"
    assert not any(a[0] == "start" for a in engine.calls)


def test_both_sides_capture_compatible_skips_the_check(tmp_path: Path) -> None:
    (tmp_path / "scratch").mkdir()
    engine = FakeEngine(SCHEMA_TEXT)
    engine.cgroup_root = tmp_path / "cgroup"
    profile = TrialProfile.from_config(trials_config(tmp_path, capture_compatible=True))
    executor = make_executor(tmp_path, engine, profile, [], Clock())
    executor.submit(obligation(engine, profile, capture_compatible=True), EXE)
    run_to(executor, "running")  # no capture state directory at all, yet allowed


# --- outcomes ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sut_at", "driver_at", "driver_code", "exit_class", "ambiguous"),
    [
        # Both exited before the tick: the earlier FinishedAt decides.
        ("2026-12-09T10:00:02.000000002Z", "2026-12-09T10:00:02.000000001Z", 0, "ok", False),
        ("2026-12-09T10:00:02.000000002Z", "2026-12-09T10:00:01Z", 3, "driver_error", False),
        ("2026-12-09T10:00:01.5Z", "2026-12-09T10:00:02.000000001Z", 0, "sut_exited", False),
        # Offsets are honoured: 11:00:01+01:00 is before 10:00:02Z.
        ("2026-12-09T11:00:01+01:00", "2026-12-09T10:00:02Z", 0, "sut_exited", False),
        # A tie, or a missing, zero or unparseable FinishedAt: current behaviour, recorded.
        ("2026-12-09T10:00:02.5Z", "2026-12-09T10:00:02.500000000Z", 0, "sut_exited", True),
        (None, "2026-12-09T10:00:01Z", 0, "sut_exited", True),
        ("0001-01-01T00:00:00Z", "2026-12-09T10:00:01Z", 0, "sut_exited", True),
        ("yesterday", "2026-12-09T10:00:01Z", 0, "sut_exited", True),
    ],
)
def test_both_exited_before_the_tick_classifies_by_finish_order(  # noqa: PLR0913
    setup: tuple,
    sut_at: str | None,
    driver_at: str,
    driver_code: int,
    exit_class: str,
    ambiguous: bool,
) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish("sut", 1, finished_at=sut_at)
    engine.finish("driver", driver_code, finished_at=driver_at)
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == exit_class
    assert attempt["result"].get("exit_order_ambiguous", False) is ambiguous


@pytest.mark.parametrize(
    ("event", "exit_class", "status"),
    [
        ("deadline", "timeout", "executed"),
        ("cancel", "cancelled", "cancelled"),
        ("oom", "oom", "executed"),
        ("fail", "driver_error", "executed"),
        ("sut_exit", "sut_exited", "executed"),
        ("sut_pids", "pids_exceeded", "executed"),
        ("driver_pids", "pids_exceeded", "executed"),
        ("sut_oom_event", "oom", "executed"),
    ],
)
def test_outcomes_cover_both_containers(
    setup: tuple, event: str, exit_class: str, status: str
) -> None:
    executor, engine, clock, *_ = setup
    submit(executor, engine)
    executor.attempt(EXE)["run_seconds"] = 60
    run_to(executor, "running")
    if event == "deadline":
        clock.now += 601
    elif event == "cancel":
        executor.cancel(EXE)
    elif event == "oom":
        engine.finish_driver(137, oom=True)
    elif event == "fail":
        engine.finish_driver(3)
    elif event == "sut_exit":
        engine.finish("sut", 1)
    elif event == "sut_pids":
        engine.pids_hit("sut")
        engine.finish("sut", 2)
    elif event == "driver_pids":
        engine.pids_hit("driver")
        engine.finish_driver(2)
    elif event == "sut_oom_event":
        engine.oom_event("sut")
        engine.finish("sut", 137)
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == exit_class
    assert attempt["result"]["status"] == status
    assert not engine.containers and not engine.networks


def test_classify_precedence() -> None:
    assert classify({"exit_class": "preempted", "pids_events": {"sut": 1}}) == "preempted"
    assert (
        classify({"exit_class": "ok", "pids_events": {"sut": 1}, "oom_events": {"sut": 1}})
        == "pids_exceeded"
    )
    assert classify({"exit_class": "ok", "roles": {"sut": {"oom_killed": True}}}) == "oom"
    assert classify({"exit_class": "ok"}) == "ok"


def test_unmonitorable_container_is_stopped(setup: tuple) -> None:
    executor, engine, *_ = setup
    engine.cgroup_root = None
    submit(executor, engine)
    attempt = finish(executor, 12)
    assert attempt["result"]["status"] == "cancelled"
    assert attempt["result"]["exit_class"] == "pids_unmonitored"
    assert not engine.containers


def test_foreign_or_missing_endpoint_stops_attempt(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    next(iter(engine.networks.values()))["Containers"]["intruder"] = {}
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == "isolation_violation"
    assert attempt["phase"] == "cancelled"


def test_one_trial_at_a_time_and_no_local_retry(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    with pytest.raises(ValueError, match="in flight"):
        executor.submit(obligation(engine, executor.profile), "exe_" + "f" * 32)
    run_to(executor, "running")
    engine.finish_driver(0)
    finish(executor)
    with pytest.raises(ValueError, match="new execution"):
        submit(executor, engine)
    with pytest.raises(ValueError):
        executor.submit(obligation(engine, executor.profile), "tgt_" + "f" * 32)


def test_network_subnet_clash_walks_to_next_slot(setup: tuple) -> None:
    executor, engine, *_ = setup
    engine.fail_network_create = 2
    submit(executor, engine)
    run_to(executor, "verified")


# --- application delivery always wins --------------------------------------------------------


def test_preempt_stops_a_running_trial_at_once(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "partial.txt").write_text("half")
    executor.preempt()
    assert not engine.containers and not engine.networks  # removed before returning
    attempt = finish(executor)
    assert attempt["result"]["status"] == "cancelled"
    assert attempt["result"]["exit_class"] == "preempted"
    assert [f["path"] for f in attempt["result"]["files"]] == ["partial.txt"]


def test_preempt_before_start_cancels(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "verified")
    executor.preempt()
    assert executor.attempt(EXE)["result"] == {"status": "cancelled", "reason": "preempted"}
    assert not engine.containers and not engine.networks


def test_preempt_never_raises(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")

    def broken(*args: object, **kwargs: object) -> list:
        from bagel_mcp.sink.publish.trials.engine import EngineError

        raise EngineError("Docker operation failed: container ls")

    engine.labelled = broken
    executor.preempt()  # must not raise


def test_recovery_problems_block_only_new_trials(setup: tuple) -> None:
    executor, engine, *_ = setup
    executor.state["recovery_blocked"] = True
    assert not executor.in_flight()
    assert not executor.accepting()
    with pytest.raises(ValueError, match="recovery is blocked"):
        submit(executor, engine)


# --- removal, collection, recovery -------------------------------------------------------------


def test_removal_failure_ends_the_attempt_and_blocks_only_new_trials(setup: tuple) -> None:
    """Exited survivors cannot write any more: their output is collected."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.sticky = True
    engine.finish("sut", 0)
    engine.finish_driver(0)
    attempt = finish(executor)
    assert attempt["phase"] == "executed"
    assert attempt["result"]["removal_failed"] is True
    assert executor.state["recovery_blocked"] is True
    assert not executor.in_flight()


def test_a_live_survivor_is_never_collected(setup: tuple) -> None:
    """A container that could not be removed and still runs may change its output."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "partial.txt").write_text("half")
    engine.sticky = True
    engine.finish_driver(0)  # the SUT keeps running and cannot be removed
    attempt = finish(executor)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] == "removal_failed"
    assert attempt["result"]["scratch_retained"] is True
    assert (tmp / "scratch" / EXE / "partial.txt").exists()
    assert not (executor.root / "executions" / EXE / "manifest.json").exists()
    assert executor.state["recovery_blocked"] is True


def test_collection_failure_retries_into_a_fresh_directory(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    real = executor._collect
    calls = []

    def flaky(  # noqa: PLR0913
        execution_id: str,
        attempt: dict,
        *,
        partial: bool,
        fence: object = None,
        lock: object = None,
        commit: object = None,
    ) -> dict:
        calls.append(1)
        if len(calls) == 1:
            base = executor.root / "executions" / execution_id
            (base / "artifacts.partial-x").mkdir(parents=True)
            (base / "artifacts.partial-x" / "a.txt").write_text("stale")
            raise OSError(28, "No space left on device")
        return real(execution_id, attempt, partial=partial, fence=fence, lock=lock, commit=commit)

    monkeypatch.setattr(executor, "_collect", flaky)
    engine.finish_driver(0)
    attempt = finish(executor, 12)
    assert attempt["phase"] == "executed"
    assert len(calls) == 2
    assert not list((executor.root / "executions" / EXE).glob("artifacts.partial-*"))


def test_persistent_collection_failure_ends_interrupted(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")

    def broken(*args: object, **kwargs: object) -> dict:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(executor, "_collect", broken)
    engine.finish_driver(0)
    attempt = finish(executor, 20)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] == "collect_failed"
    assert executor.accepting()  # not wedged


def test_recovery_stops_survivors_and_keeps_partial_evidence(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "partial.txt").write_text("half")
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert not engine.containers and not engine.networks
    # Through the survivor-checked removal step, then collected on later ticks.
    assert restarted.attempt(EXE)["phase"] == "removing"
    attempt = finish(restarted)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["started"] is True
    assert attempt["result"]["partial"] is True
    assert [f["path"] for f in attempt["result"]["files"]] == ["partial.txt"]
    assert not engine.containers and not engine.networks
    assert restarted.accepting()


def test_recovery_is_idempotent_after_collection(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "f.txt").write_text("x")
    executor.attempt(EXE)["phase"] = "collecting"  # crashed after collection finished
    executor._collect(EXE, executor.attempt(EXE), partial=False)
    executor.save()
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert [f["path"] for f in finish(restarted)["result"]["files"]] == ["f.txt"]


def test_slow_recovery_collection_never_delays_application_delivery(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup recovery returns at once; a hung collection is bounded by its deadline.

    Installs and rollbacks run after recover() and between ticks (preempt included),
    so neither may wait on collecting a huge or slow scratch directory.
    """
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    release = threading.Event()
    started = threading.Event()

    def hung(*args: object, **kwargs: object) -> dict:
        started.set()
        release.wait(3)
        raise OSError("released")

    monkeypatch.setattr(Executor, "_collect", hung)
    began = time.monotonic()
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    run_to(restarted, "collecting")  # removal re-check, then the detached collection
    assert started.wait(5)
    restarted.tick()  # still collecting: returns without waiting
    restarted.preempt("rollback")  # application delivery proceeds
    assert time.monotonic() - began < 2
    assert restarted.attempt(EXE)["phase"] == "collecting"
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + 1
    restarted.tick()
    attempt = restarted.attempt(EXE)
    # The preempt recorded a cancel request, and a cancel request wins.
    assert attempt["phase"] == "cancelled"
    assert attempt["result"]["ended_as"] == "interrupted"
    assert attempt["result"]["cancel_reason"] == "rollback"
    assert attempt["result"]["reason"] == "collect_timeout"
    assert attempt["result"]["started"] is True
    release.set()


# --- lifecycle: cancellation wins in every phase -----------------------------------------------


class PendingPull(FakePull):
    def poll(self) -> int | None:
        return None if not self.killed else -9


def _hold_collection(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    release = threading.Event()
    real = Executor._collect

    def held(self: Executor, *args: object, **kwargs: object) -> dict:
        release.wait(5)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Executor, "_collect", held)
    return release


@pytest.mark.parametrize("phase", ["seen", "pulling", "pulled", "verified"])
def test_cancel_before_start_ends_cancelled_and_cleans_up(
    setup: tuple, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """pulling, creating (pulled) and starting (verified) cancel like seen: never rejected."""
    executor, engine, clock, stamped, tmp = setup
    pulls: list = []
    if phase == "pulling":
        real_pull = engine.pull

        def pending(image: str, platform: str) -> FakePull:
            real_pull(image, platform)
            pulls.append(PendingPull())
            return pulls[-1]

        monkeypatch.setattr(engine, "pull", pending)
    submit(executor, engine)
    run_to(executor, phase)
    executor.cancel(EXE)
    attempt = finish(executor)
    assert attempt["phase"] == "cancelled"
    assert attempt["result"] == {"status": "cancelled", "reason": "cancelled"}
    assert all(p.killed for p in pulls) and (phase != "pulling" or pulls)
    assert not engine.containers and not engine.networks
    assert not (tmp / "scratch" / EXE).exists()
    assert executor.accepting()


@pytest.mark.parametrize("phase", ["running", "stopping", "removing", "stopped", "collecting"])
def test_cancel_after_start_ends_cancelled_with_its_evidence(
    setup: tuple, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    executor, engine, clock, stamped, tmp = setup
    release = _hold_collection(monkeypatch)
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "out.txt").write_text("evidence")
    if phase != "running":
        engine.finish_driver(0)
        run_to(executor, phase)
    executor.cancel(EXE)
    release.set()
    attempt = finish(executor)
    assert attempt["phase"] == "cancelled"
    assert [f["path"] for f in attempt["result"]["files"]] == ["out.txt"]
    if phase == "running":
        assert attempt["result"]["exit_class"] == "cancelled"
    else:  # the run had already ended ok; the request still wins, the facts are kept
        assert attempt["result"]["exit_class"] == "ok"
        assert attempt["result"]["ended_as"] == "executed"
        assert attempt["result"]["cancel_reason"] == "cancelled"


def test_a_pull_timeout_is_still_a_rejection(setup: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    executor, engine, clock, *_ = setup
    pulls: list = []
    monkeypatch.setattr(engine, "pull", lambda *a: pulls.append(PendingPull()) or pulls[-1])
    submit(executor, engine)
    run_to(executor, "pulling")
    clock.now += executor_module.PULL_TIMEOUT_SECONDS + 1
    attempt = finish(executor)
    assert attempt["phase"] == "rejected"
    assert "timed out" in attempt["result"]["detail"]
    assert len(pulls) == 2 and all(p.killed for p in pulls)


def test_a_pull_that_fails_to_start_kills_the_one_already_running(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink.publish.trials.engine import EngineError

    executor, engine, *_ = setup
    pulls: list = []

    def second_fails(image: str, platform: str) -> FakePull:
        if pulls:
            raise EngineError("Docker operation failed: pull")
        pulls.append(PendingPull())
        return pulls[-1]

    monkeypatch.setattr(engine, "pull", second_fails)
    submit(executor, engine)
    attempt = finish(executor)
    assert attempt["phase"] == "rejected"
    assert pulls and pulls[0].killed


def _tick_through(executor: Executor, clock: Clock, limit: int = 30) -> dict:
    """Tick with the clock moving on, so engine backoff never stalls the test."""
    for _ in range(limit):
        if executor.attempt(EXE)["phase"] in ("executed", "cancelled", "rejected", "interrupted"):
            break
        executor.tick()
        clock.now += executor_module.ENGINE_BACKOFF_MAX
        thread = executor._collections.get(EXE)
        if thread:
            thread[0].join(5)
    return executor.attempt(EXE)


def _inspect_fails_once(engine: FakeEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp.sink.publish.trials.engine import EngineError

    real = engine.inspect

    def once(kind: str, name: str) -> dict | None:
        monkeypatch.setattr(engine, "inspect", real)
        raise EngineError("Docker operation failed: container inspect")

    monkeypatch.setattr(engine, "inspect", once)


def test_an_engine_error_while_running_ends_interrupted_not_cancelled(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: an engine failure is not an operator decision."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "out.txt").write_text("evidence")
    _inspect_fails_once(engine, monkeypatch)
    attempt = _tick_through(executor, clock)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["status"] == "interrupted"
    assert attempt["result"]["exit_class"] == "engine_error"
    assert attempt["result"]["failure"]["detail"].endswith("container inspect")
    assert "cancel_reason" not in attempt["result"]
    assert [f["path"] for f in attempt["result"]["files"]] == ["out.txt"]  # evidence kept
    assert executor.engine_unavailable is None  # the engine answered again


def test_a_real_cancel_still_wins_over_an_engine_error(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor, engine, clock, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    executor.cancel(EXE)
    _inspect_fails_once(engine, monkeypatch)
    attempt = _tick_through(executor, clock)
    assert attempt["phase"] == "cancelled"


def test_engine_down_backs_off_to_60s_logs_once_and_blocks_only_new_trials(
    setup: tuple, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bagel_mcp.sink.publish.trials.engine import EngineError

    executor, engine, clock, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopping")
    real, tries = engine.labelled, []

    def down(kind: str, label: str) -> list[str]:
        tries.append(clock.now)
        raise EngineError("Docker operation failed: container ls")

    monkeypatch.setattr(engine, "labelled", down)
    caplog.set_level("WARNING", logger="fleet-trials")
    start = clock.now
    for _ in range(600):  # ten simulated minutes, one tick per second
        executor.tick()
        clock.now += 1
    gaps = [round(b - a) for a, b in itertools.pairwise(tries)]
    assert gaps[:6] == [1, 2, 4, 8, 16, 32] and set(gaps[6:]) == {60}
    assert executor.attempt(EXE)["phase"] == "stopping"  # still retrying, never abandoned
    status = executor.status()
    assert status["engine_unavailable"]["detail"].endswith("container ls")
    assert status["accepting"] is False and status["in_flight"] == [EXE]
    down_lines = [r for r in caplog.records if "engine unavailable" in r.getMessage()]
    assert len(down_lines) == 1  # once per state change, not per tick
    with pytest.raises(ValueError, match="in flight"):
        executor.submit(obligation(engine, executor.profile), "exe_" + "d" * 32)
    monkeypatch.setattr(engine, "labelled", real)  # the engine comes back
    clock.now = start + 3600
    attempt = _tick_through(executor, clock)
    assert attempt["phase"] == "executed" and attempt["result"]["exit_class"] == "ok"
    assert executor.status()["engine_unavailable"] is None
    assert [r for r in caplog.records if "available again" in r.getMessage()]


def test_engine_down_at_startup_clears_on_the_next_successful_engine_call(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """recover() saw no engine and nothing is in flight: never restart-required."""
    from bagel_mcp.sink.publish.trials.engine import EngineError

    executor, engine, clock, stamped, tmp = setup
    engine.run(
        [
            "network",
            "create",
            "--subnet",
            "10.9.0.0/28",
            "--label",
            "bagel.trial.execution=x",
            "orphan",
        ]
    )
    real, probes = engine.labelled, []

    def down(kind: str, label: str) -> list[str]:
        probes.append(clock.now)
        raise EngineError("Docker operation failed: container ls")

    monkeypatch.setattr(engine, "labelled", down)
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert restarted.status()["engine_unavailable"] is not None
    assert restarted.state["recovery_blocked"] is True and not restarted.accepting()
    probes.clear()
    for _ in range(200):  # still down: probed with the same backoff, not every tick
        restarted.tick()
        clock.now += 1
    gaps = [round(b - a) for a, b in itertools.pairwise(probes)]
    assert gaps[:6] == [1, 2, 4, 8, 16, 32] and set(gaps[6:]) == {60}
    monkeypatch.setattr(engine, "labelled", real)  # the engine comes back
    clock.now += executor_module.ENGINE_BACKOFF_MAX
    restarted.tick()
    assert restarted.status()["engine_unavailable"] is None
    assert restarted.state["recovery_blocked"] is False  # the sweep recover() missed ran
    assert not engine.networks and restarted.accepting()


def test_a_recovered_attempt_clears_engine_unavailable_when_its_step_succeeds(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink.publish.trials.engine import EngineError

    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    real = engine.labelled

    def down(kind: str, label: str) -> list[str]:
        raise EngineError("Docker operation failed: container ls")

    monkeypatch.setattr(engine, "labelled", down)
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert restarted.status()["engine_unavailable"] is not None
    monkeypatch.setattr(engine, "labelled", real)
    restarted.tick()  # the removing step reaches the engine and succeeds
    assert restarted.status()["engine_unavailable"] is None
    # The sweep recover() owed runs once the recovered attempt is done (host reboot,
    # Docker up after the worker): new trials are not refused until a restart.
    _tick_through(restarted, clock)
    restarted.tick()
    assert restarted.state["recovery_blocked"] is False
    assert restarted.accepting()


def _retain(executor: Executor, tmp: Path, execution_id: str, size: int) -> None:
    """A terminal attempt that kept its scratch as evidence (as interrupted ones do)."""
    directory = tmp / "scratch" / execution_id
    directory.mkdir()
    (directory / "big.bin").write_bytes(b"x" * size)
    executor.state["attempts"][execution_id] = {"phase": "seen", "cancel": None}
    executor._end(
        executor.attempt(execution_id),
        "interrupted",
        {"reason": "collect_failed", "scratch_retained": True},
    )


def test_retained_scratch_is_measured_once_and_reported(setup: tuple) -> None:
    executor, engine, clock, stamped, tmp = setup
    other = "exe_" + "c" * 32
    _retain(executor, tmp, other, 300_000)
    recorded = executor.attempt(other)["retained_scratch_bytes"]
    assert recorded >= 300_000
    status = executor.status()
    assert status["retained_scratch"] == [{"execution_id": other, "bytes": recorded}]
    assert status["retained_scratch_bytes"] == recorded
    shutil.rmtree(tmp / "scratch" / other)  # operator cleanup is the only way to free it
    assert executor.status()["retained_scratch"] == []


def test_scratch_full_refuses_a_new_trial_until_the_operator_frees_it(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor, engine, clock, stamped, tmp = setup
    other = "exe_" + "c" * 32
    _retain(executor, tmp, other, 400_000)
    retained = executor.attempt(other)["retained_scratch_bytes"]
    need = obligation(engine, executor.profile)["limits"]["output_total_bytes"]
    # The configured size stays a hard limit: leave less than one trial's outputs.
    executor.profile = dataclasses.replace(executor.profile, scratch_max_bytes=retained + need - 1)
    submit(executor, engine)
    attempt = finish(executor)
    assert attempt["phase"] == "rejected"
    assert attempt["result"]["reason"] == "scratch_full"
    assert attempt["result"]["retained_scratch"] == [{"execution_id": other, "bytes": retained}]
    assert not engine.calls or not any(c[0] == "pull" for c in engine.calls)  # nothing pulled
    shutil.rmtree(tmp / "scratch" / other)  # operator removal
    nxt = "exe_" + "d" * 32
    executor.submit(obligation(engine, executor.profile), nxt)
    executor.tick()
    assert executor.attempt(nxt)["phase"] == "pulling"


def test_preempt_while_stopping_keeps_the_pids_classification(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.pids_hit("sut")
    engine.finish("sut", 2)
    run_to(executor, "stopping")
    executor.preempt()
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == "pids_exceeded"
    assert attempt["phase"] == "cancelled"  # the preempt request still wins


# --- lifecycle: crash or restart at each step ------------------------------------------------


def test_crash_between_manifest_and_scratch_cleanup_is_finished_by_recovery(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: a reused manifest must still remove the attempt's scratch."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    scratch_dir = tmp / "scratch" / EXE
    (scratch_dir / "out.txt").write_text("evidence")
    real_rmtree = executor_module.shutil.rmtree

    def crash_before_scratch_cleanup(path: object, *args: object, **kwargs: object) -> None:
        if Path(path) == scratch_dir:
            raise SystemExit("worker killed")  # after the manifest was published
        real_rmtree(path, *args, **kwargs)

    attempt = executor.attempt(EXE)
    attempt["phase"] = "collecting"
    executor.save()
    with monkeypatch.context() as patch:
        patch.setattr(executor_module.shutil, "rmtree", crash_before_scratch_cleanup)
        with pytest.raises(SystemExit):
            executor._collect(EXE, attempt, partial=False)
    manifest_path = executor.root / "executions" / EXE / "manifest.json"
    published = json.loads(manifest_path.read_text())
    assert scratch_dir.exists()
    for _ in range(2):  # recovery is idempotent
        restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    result = finish(restarted)["result"]
    assert not scratch_dir.exists()
    assert [f["path"] for f in result["files"]] == ["out.txt"]
    assert json.loads(manifest_path.read_text()) == published
    assert restarted.accepting()


@pytest.mark.parametrize("phase", ["seen", "pulling", "pulled", "verified", "running"])
def test_a_cancel_recorded_before_a_crash_still_wins(setup: tuple, phase: str) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, phase)
    executor.cancel(EXE)  # journaled; the worker dies before the next tick
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    attempt = finish(restarted)
    assert attempt["phase"] == "cancelled"
    assert attempt["result"]["cancel_reason"] == "cancelled"
    assert attempt["result"]["ended_as"] == "interrupted"
    assert not engine.containers and not engine.networks


@pytest.mark.parametrize("phase", ["running", "stopping", "removing", "stopped", "collecting"])
def test_restart_with_the_engine_down_still_journals_recovery(
    setup: tuple, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """An unreachable engine must not leave an attempt in a phase whose state is gone."""
    from bagel_mcp.sink.publish.trials.engine import EngineError

    executor, engine, clock, stamped, tmp = setup
    _hold_collection(monkeypatch).set()
    submit(executor, engine)
    run_to(executor, "running")
    if phase != "running":
        engine.finish_driver(0)
        run_to(executor, phase)
    real = engine.labelled

    def down(kind: str, label: str) -> list[str]:
        raise EngineError("Docker operation failed: container ls")

    monkeypatch.setattr(engine, "labelled", down)
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    attempt = restarted.attempt(EXE)
    assert attempt["recovered"] is True
    assert attempt["phase"] in ("removing", "stopped")
    assert restarted.state["recovery_blocked"] is True
    monkeypatch.setattr(engine, "labelled", real)  # the engine comes back
    attempt = finish(restarted)
    assert attempt["phase"] == "interrupted" and attempt["result"]["started"] is True


def test_a_recovered_attempt_refuses_new_trials_until_terminal(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One active attempt: a recovered attempt holds the slot in every phase until terminal."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    release = _hold_collection(monkeypatch)
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    other = "exe_" + "d" * 32
    for phase in ("removing", "stopped", "collecting"):
        assert restarted.attempt(EXE)["phase"] == phase
        assert not restarted.accepting()
        with pytest.raises(ValueError, match="in flight"):
            restarted.submit(obligation(engine, restarted.profile), other)
        restarted.tick()
    assert other not in restarted.state["attempts"]
    release.set()
    assert finish(restarted)["phase"] == "interrupted"
    assert restarted.accepting()
    restarted.submit(obligation(engine, restarted.profile), other)
    assert restarted.attempt(other)["phase"] == "seen"


def test_collections_that_crash_the_worker_stop_at_the_cap(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A collection that takes the worker down every time must not retry forever."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    crashed = threading.Event()  # never set: each collection "dies" with its worker

    def dies(*args: object, **kwargs: object) -> dict:
        crashed.wait(10)
        raise OSError("worker gone")

    monkeypatch.setattr(Executor, "_collect", dies)
    current, restarts = executor, 0
    while current.attempt(EXE)["phase"] != "interrupted":
        assert restarts <= executor_module.COLLECT_ATTEMPTS, "collection retried forever"
        current = make_executor(tmp, engine, executor.profile, stamped, clock)  # the crash
        restarts += 1
        for _ in range(4):  # the removal re-check, then the collection starts (or the cap)
            if current.attempt(EXE)["phase"] in ("collecting", "interrupted"):
                break
            current.tick()
    attempt = current.attempt(EXE)
    assert restarts == executor_module.COLLECT_ATTEMPTS + 1
    assert attempt["collect_attempts"] == executor_module.COLLECT_ATTEMPTS
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] == "collect_attempts_exhausted"
    assert attempt["result"]["started"] is True
    assert current.accepting()
    crashed.set()


def test_recovery_blocks_when_containers_survive(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.sticky = True
    executor.recover()
    assert executor.state["recovery_blocked"] is True
    assert finish(executor)["phase"] == "interrupted"
    assert not executor.in_flight()
    with pytest.raises(ValueError, match="recovery is blocked"):
        executor.submit(obligation(engine, executor.profile), "exe_" + "f" * 32)


def test_recovery_removes_orphans_it_never_journaled(setup: tuple) -> None:
    executor, engine, *_ = setup
    engine.run(
        [
            "network",
            "create",
            "--subnet",
            "10.9.0.0/28",
            "--label",
            "bagel.trial.execution=x",
            "orphan",
        ]
    )
    executor.recover()
    assert not engine.networks
    assert executor.state["recovery_blocked"] is False


def test_unreachable_engine_blocks_recovery(tmp_path: Path) -> None:
    class Down(FakeEngine):
        def labelled(self, kind: str, label: str) -> list[str]:
            from bagel_mcp.sink.publish.trials.engine import EngineError

            raise EngineError("Docker operation failed: container ls")

    (tmp_path / "scratch").mkdir()
    executor = Executor(
        tmp_path / "state",
        TrialProfile.from_config(trials_config(tmp_path)),
        Down(SCHEMA_TEXT),
        verify_scratch=lambda *a, **k: None,
    )
    executor.recover()
    assert not executor.accepting()


# --- isolation helpers -----------------------------------------------------------------------


def test_network_plan_matches_the_enumerated_slots_for_a_small_pool() -> None:
    """The direct computation gives exactly the addresses the old list() gave."""
    import ipaddress

    pool = ipaddress.ip_network("10.9.0.0/24")
    slots = list(pool.subnets(new_prefix=isolation.SUBNET_PREFIX))
    for n in range(64):
        execution_id = "exe_" + f"{n:032x}"
        for offset in range(isolation.NETWORK_ATTEMPTS):
            plan = isolation.plan_network(execution_id, str(pool), offset)
            index = (int(hashlib.sha256(execution_id.encode()).hexdigest(), 16) + offset) % len(
                slots
            )
            hosts = list(slots[index].hosts())
            assert plan.subnet == str(slots[index])
            assert (plan.gateway, plan.sut_ip, plan.driver_ip, plan.dns_ip) == (
                str(hosts[0]),
                str(hosts[1]),
                str(hosts[2]),
                str(hosts[-1]),
            )


def test_network_plan_for_a_slash_8_pool_is_cheap() -> None:
    """A /8 has about a million /28 slots; none may be materialized on the worker path."""
    import ipaddress
    import tracemalloc

    tracemalloc.start()
    try:
        plans = [
            isolation.plan_network(EXE, "10.0.0.0/8", offset)
            for offset in range(isolation.NETWORK_ATTEMPTS)
        ]
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024
    pool = ipaddress.ip_network("10.0.0.0/8")
    for plan in plans:
        subnet = ipaddress.ip_network(plan.subnet)
        assert subnet.prefixlen == isolation.SUBNET_PREFIX and subnet.subnet_of(pool)
    assert len({p.subnet for p in plans}) == isolation.NETWORK_ATTEMPTS


def test_network_plan_addresses() -> None:
    plan = isolation.plan_network(EXE, "10.213.0.0/16")
    assert plan.subnet.endswith("/28")
    assert len({plan.gateway, plan.sut_ip, plan.driver_ip, plan.dns_ip}) == 4
    assert isolation.plan_network(EXE, "10.213.0.0/16", 1).subnet != plan.subnet


def test_overheads_scale_with_cpus_and_guest_budget() -> None:
    facts = isolation.EngineFacts((28, 5), {}, "linux/arm64", "/var/lib/docker", 8)
    policy, memory = isolation.overheads("runsc", facts, None, None)
    assert policy == {"base": 64, "per_cpu": 4, "per_guest_pid": 2}
    assert memory == 128 * 2**20
    assert isolation.pid_headroom(policy, 64, 8) == 64 + 32 + 128
    fixed, memory = isolation.overheads("runsc", facts, 300, 0)
    assert isolation.pid_headroom(fixed, 64, 8) == 300 and memory == 0
    assert isolation.overheads("runc", facts, None, None) == ({"fixed": 0}, 0)


def test_profile_digest_is_hardware_independent() -> None:
    small = isolation.EngineFacts((28, 5), {}, "linux/arm64", "/var/lib/docker", 4)
    large = isolation.EngineFacts((28, 5), {}, "linux/amd64", "/srv/docker", 64)
    digests = set()
    for facts, path in ((small, "/usr/local/bin/runsc"), (large, "/opt/gvisor/runsc")):
        policy, memory = isolation.overheads("runsc", facts, None, None)
        role = {
            "name": "runsc",
            "path": path,
            "args": [],
            "pid_overhead": policy,
            "memory_overhead": memory,
        }
        digests.add(isolation.profile_digest(role, role))
    assert len(digests) == 1


def test_find_cgroup_v1_and_v2(tmp_path: Path) -> None:
    from bagel_mcp.sink.publish.trials import pids

    cid = "c" * 64
    v2 = tmp_path / "v2" / "system.slice" / f"docker-{cid}.scope"
    v2.mkdir(parents=True)
    (v2 / "pids.events").write_text("max 3\n")
    (v2 / "memory.events").write_text("low 0\noom 1\noom_kill 2\n")
    assert pids.find_cgroup(tmp_path / "v2", cid) == v2
    assert pids.max_events(v2 / "pids.events") == 3
    assert pids.oom_kills(v2 / "memory.events") == 2
    v1 = tmp_path / "v1" / "pids" / "docker" / cid
    v1.mkdir(parents=True)
    (v1 / "pids.events").write_text("max 0\n")
    assert pids.find_cgroup(tmp_path / "v1", cid) == v1
    assert pids.find_cgroup(tmp_path / "v1", "short") is None
    assert pids.max_events(tmp_path / "missing") is None


# --- approval binding and local params at admission --------------------------------------------


def test_submit_recomputes_the_approval_digest_for_this_tenant(setup: tuple) -> None:
    executor, engine, *_ = setup
    value = obligation(engine, executor.profile)
    value["approval_digest"] = contract.approval_digest(value, "another-tenant")
    with pytest.raises(ValueError, match="re-approval"):
        executor.submit(value, EXE)


def test_submit_needs_an_enrolled_tenant(setup: tuple) -> None:
    executor, engine, *_ = setup
    executor._tenant = lambda: None
    with pytest.raises(ValueError, match="enrolled tenant"):
        submit(executor, engine)


def test_submit_applies_the_local_params_policy(setup: tuple) -> None:
    executor, engine, *_ = setup
    with pytest.raises(ValueError, match="identity"):
        submit(executor, engine, params={"candidate": 1}, envelope=None)


def test_late_collection_cannot_change_evidence(setup: tuple) -> None:
    import threading

    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    fence = threading.Event()
    fence.set()
    with pytest.raises(TimeoutError):
        executor._collect(EXE, executor.attempt(EXE), partial=False, fence=fence)
    base = executor.root / "executions" / EXE
    assert not (base / "artifacts").exists()
    assert not list(base.glob("artifacts.partial-*"))


def _identity_with_cert(tmp_path: Path, cn: str, tenant: str, robot: str) -> object:
    import datetime as dt
    from types import SimpleNamespace

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "robot.crt"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return SimpleNamespace(tenant=tenant, robot_id=robot, cert_path=path)


def test_enrolled_tenant_is_cross_checked_with_the_certificate_cn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    from bagel_mcp.sink.publish.trials import executor as module

    # Other suites reload this module; patch the object the function will import.
    identity_module = importlib.import_module("bagel_mcp.sink.publish.identity")

    good = _identity_with_cert(tmp_path, "acme/robot1", "acme", "robot1")
    monkeypatch.setattr(identity_module, "load_identity", lambda directory: good)
    assert module._enrolled_tenant() == "acme"

    bad = _identity_with_cert(tmp_path, "other/robot1", "acme", "robot1")
    monkeypatch.setattr(identity_module, "load_identity", lambda directory: bad)
    with pytest.raises(ValueError, match="does not match the certificate CN"):
        module._enrolled_tenant()


def test_cn_mismatch_refuses_admission(setup: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    from bagel_mcp.sink.publish.trials import executor as module

    # Other suites reload this module; patch the object the function will import.
    identity_module = importlib.import_module("bagel_mcp.sink.publish.identity")

    executor, engine, clock, stamped, tmp = setup
    bad = _identity_with_cert(tmp, "other/robot1", TENANT, "robot1")
    monkeypatch.setattr(identity_module, "load_identity", lambda directory: bad)
    executor._tenant = module._enrolled_tenant
    with pytest.raises(ValueError, match="does not match the certificate CN"):
        submit(executor, engine)
    assert EXE not in executor.state["attempts"]


# --- follow-ups: deadline timer, fence lock, shared uids, one owner reader ------------------


def test_deadline_timer_kills_containers_without_waiting_for_a_tick(setup: tuple) -> None:
    import time

    executor, engine, clock, *_ = setup
    submit(executor, engine)
    executor.attempt(EXE)["run_seconds"] = 0.2
    run_to(executor, "running")
    deadline = time.monotonic() + 5
    while not any(a[0] == "kill" for a in engine.calls):  # no tick in between
        assert time.monotonic() < deadline, "the deadline timer never fired"
        time.sleep(0.05)
    assert all(
        c["State"]["Status"] == "exited"
        for n, c in engine.containers.items()
        if n.endswith(("-sut", "-driver"))
    )
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == "timeout"


def test_deadline_timer_is_cancelled_when_the_trial_ends_first(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    finish(executor)
    assert EXE not in executor._timers
    assert not any(a[0] == "kill" for a in engine.calls)


def test_fence_and_commit_share_one_lock(setup: tuple) -> None:
    import threading

    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    fence, lock = threading.Event(), threading.Lock()
    lock.acquire()  # the timeout path holds the lock while it fences
    result: dict = {}

    def run() -> None:
        try:
            result["manifest"] = executor._collect(
                EXE, executor.attempt(EXE), partial=False, fence=fence, lock=lock
            )
        except TimeoutError as exc:
            result["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(0.3)
    assert worker.is_alive()  # blocked before making anything visible
    fence.set()
    lock.release()
    worker.join(5)
    assert isinstance(result.get("error"), TimeoutError)
    base = executor.root / "executions" / EXE
    assert not (base / "artifacts").exists() and not (base / "manifest.json").exists()
    assert stamped == []


# --- Bagelistan Review P2s and P3s on #369 ---------------------------------------------------


def test_a_commit_is_never_reported_as_a_timeout(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2: the deadline lands while the collector removes scratch after committing."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    scratch_dir = tmp / "scratch" / EXE
    (scratch_dir / "a.txt").write_text("a")
    in_rmtree, release = threading.Event(), threading.Event()
    real_rmtree = executor_module.shutil.rmtree

    def slow_scratch_removal(path: object, *args: object, **kwargs: object) -> None:
        if Path(path) == scratch_dir:
            in_rmtree.set()
            release.wait(10)
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(executor_module.shutil, "rmtree", slow_scratch_removal)
    engine.finish_driver(0)
    run_to(executor, "collecting")
    assert in_rmtree.wait(10)  # committed; now removing scratch
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + 1
    executor.tick()
    release.set()
    attempt = executor.attempt(EXE)
    assert attempt["phase"] == "executed"
    assert "scratch_retained" not in attempt["result"]
    assert [f["path"] for f in attempt["result"]["files"]] == ["a.txt"]


def test_the_tick_never_waits_for_the_commit_lock(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 (also Codex P1): stamping under the lock must not stall the worker loop."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    stamping, release = threading.Event(), threading.Event()
    real_atomic = executor_module.atomic

    def slow_manifest(path: Path, data: object) -> None:  # inside the commit lock
        if Path(path).name == "manifest.json":
            stamping.set()
            release.wait(10)
        real_atomic(path, data)

    monkeypatch.setattr(executor_module, "atomic", slow_manifest)
    engine.finish_driver(0)
    run_to(executor, "collecting")
    assert stamping.wait(10)  # the collector holds the lock
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + 1
    began = time.monotonic()
    executor.tick()
    assert time.monotonic() - began < 1.0  # looked, did not wait
    assert executor.attempt(EXE)["phase"] == "collecting"
    release.set()
    attempt = finish(executor)
    assert attempt["phase"] == "executed"  # it committed before any fence


def test_the_collection_cap_finishes_a_published_collection(setup: tuple) -> None:
    """P2: committed on the last attempt, then the worker died before the journal."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    attempt = executor.attempt(EXE)
    attempt["collect_attempts"] = executor_module.COLLECT_ATTEMPTS
    executor._collect(EXE, attempt, partial=False)  # committed, scratch removed
    executor.save()
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    attempt = finish(restarted)
    assert attempt["result"].get("reason") != "collect_attempts_exhausted"
    assert "scratch_retained" not in attempt["result"]
    assert [f["path"] for f in attempt["result"]["files"]] == ["a.txt"]


def test_an_engine_error_after_a_pids_event_stays_an_engine_error(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2: resource-limit evidence must not turn a failure into executed."""
    executor, engine, clock, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.pids_hit("sut")  # non-fatal: the SUT keeps running
    _inspect_fails_once(engine, monkeypatch)
    attempt = _tick_through(executor, clock)
    assert attempt["result"]["pids_events"]  # the evidence is kept
    assert attempt["result"]["exit_class"] == "engine_error"
    assert attempt["phase"] == "interrupted"


@pytest.mark.parametrize(
    ("driver_done_first", "exit_class"),
    [(True, "ok"), (False, "timeout")],
)
def test_the_deadline_flag_yields_to_an_exit_before_the_deadline(
    setup: tuple, driver_done_first: bool, exit_class: str
) -> None:
    """A driver that had exited when the timer fired was not timed out (Codex P2)."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    if driver_done_first:
        engine.finish("driver", 0)
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    executor._deadline_kill(EXE, names)  # the timer fires before the next tick
    result = finish(executor)["result"]
    assert result["exit_class"] == exit_class
    assert EXE not in executor._deadline_fired  # cleared either way


def test_a_clock_step_cannot_turn_a_timer_kill_into_a_driver_exit(setup: tuple) -> None:
    """Fleet P3: an NTP step backwards must not reclassify a timer-killed driver."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    executor._deadline_kill(EXE, names)  # both were running: the timer ended it
    # The engine's FinishedAt reads far in the past (the wall clock stepped back).
    engine.finish("driver", 137, finished_at="2000-01-01T00:00:00Z")
    assert finish(executor)["result"]["exit_class"] == "timeout"


def test_the_deadline_timer_stays_armed_until_removal_is_confirmed(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3: a stuck rm is still bounded by the deadline timer."""
    executor, engine, clock, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    stuck = PendingPull()
    monkeypatch.setattr(engine, "spawn", lambda args: stuck)
    engine.finish_driver(0)
    run_to(executor, "removing")
    executor.tick()  # rm still running: removal not confirmed
    assert EXE in executor._timers
    stuck.killed = True  # rm finishes
    run_to(executor, "collecting")
    assert EXE not in executor._timers


def test_limits_are_checked_before_scratch_full(setup: tuple) -> None:
    """P3: an over-ceiling obligation reports the limit it broke, not scratch_full."""
    executor, engine, clock, stamped, tmp = setup
    _retain(executor, tmp, "exe_" + "c" * 32, 400_000)
    executor.profile = dataclasses.replace(executor.profile, scratch_max_bytes=1)
    body = obligation(engine, executor.profile)
    body["limits"]["memory_bytes"] = executor.profile.limits_ceiling["memory_bytes"] + 1
    body["approval_digest"] = contract.approval_digest(body, TENANT)
    executor.submit(body, EXE)
    attempt = finish(executor)
    assert attempt["phase"] == "rejected"
    assert attempt["result"]["reason"] == "rejected"  # the limit, not scratch_full
    assert "memory" in attempt["result"]["detail"]


def test_tmpfs_below_one_mib_is_refused(setup: tuple) -> None:
    """tmpfs size 0 would mean unbounded to the engine: below 1 MiB is refused."""
    executor, engine, *_ = setup
    body = obligation(engine, executor.profile)
    body["limits"]["tmpfs_bytes"] = executor_module.MIN_TMPFS_BYTES - 1
    body["approval_digest"] = contract.approval_digest(body, TENANT)
    executor.submit(body, EXE)
    attempt = finish(executor)
    assert attempt["phase"] == "rejected"
    assert attempt["result"]["detail"] == "tmpfs_bytes below 1 MiB is not supported."
    assert not any(c[0] == "pull" for c in engine.calls)  # refused before any pull


def test_a_corrupt_published_manifest_ends_at_the_cap(setup: tuple) -> None:
    """Item 2: an unreadable manifest is not a published collection; no tick loop."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    base = executor.root / "executions" / EXE
    (base / "artifacts").mkdir(parents=True)
    (base / "manifest.json").write_text("{not json")
    executor.attempt(EXE)["collect_attempts"] = executor_module.COLLECT_ATTEMPTS
    executor.tick()
    attempt = executor.attempt(EXE)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] == "collect_attempts_exhausted"


def test_the_deadline_flag_is_cleared_when_the_attempt_ends(setup: tuple) -> None:
    """Item 5: the timer may fire after the attempt left running; no leaked flag."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "removing")
    executor._deadline_fired[EXE] = set()  # fired while removing (still armed there)
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == "ok"  # classification unaffected
    assert EXE not in executor._deadline_fired


def test_a_sut_exit_before_the_deadline_is_not_a_timeout(setup: tuple) -> None:
    """Codex P2: the SUT failed first, before the deadline; the timer killed the driver."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish("sut", 1, finished_at="2026-12-09T10:00:00Z")
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    executor._deadline_kill(EXE, names)  # kills the driver, which was still running
    engine.finish("driver", 137, finished_at="2099-01-01T00:00:00Z")  # after any deadline
    assert finish(executor)["result"]["exit_class"] == "sut_exited"


def test_a_commit_hung_on_storage_ends_commit_timeout(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet P3: the non-blocking fence has a bound; no attempt collects forever."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    stamping, release = threading.Event(), threading.Event()
    real_atomic = executor_module.atomic

    def hung_manifest(path: Path, data: object) -> None:  # storage hangs mid-commit
        if Path(path).name == "manifest.json":
            stamping.set()
            release.wait(10)
        real_atomic(path, data)

    monkeypatch.setattr(executor_module, "atomic", hung_manifest)
    engine.finish_driver(0)
    run_to(executor, "collecting")
    assert stamping.wait(10)
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + 1
    executor.tick()
    assert executor.attempt(EXE)["phase"] == "collecting"  # within the grace: look again
    clock.now += executor_module.COMMIT_GRACE_SECONDS + 1
    thread = executor._collections[EXE][0]
    executor.tick()
    attempt = executor.attempt(EXE)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] == "commit_timeout"
    release.set()  # storage comes back: the late commit must not land
    thread.join(10)
    base = executor.root / "executions" / EXE
    assert not (base / "manifest.json").exists()
    assert not (base / "artifacts").exists()
    assert (tmp / "scratch" / EXE / "a.txt").exists()  # retained, as the result says
    # Stamped before the commit decision, then invalidated by the rollback: nothing
    # uploadable remains (the last stamp of each path carries no owner).
    assert stamped and stamped[-1][1] is None
    assert sorted(p.name for p in stamped[-1][0]) == ["a.txt"]


def test_a_removing_step_without_an_engine_call_is_not_engine_evidence(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet P3: only a real engine call clears engine_unavailable."""
    executor, engine, clock, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    monkeypatch.setattr(engine, "spawn", lambda args: PendingPull())
    engine.finish_driver(0)
    run_to(executor, "removing")
    executor.engine_unavailable = {"since": "t", "detail": "Docker operation failed"}
    executor._backoff[EXE] = (1.0, 0.0)  # due now
    executor.tick()  # rm still running: the step returns without touching the engine
    assert executor.engine_unavailable is not None


def test_the_owed_sweep_runs_after_a_recovered_collection(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet P2 repro, second path: the engine returns during a recovered collection."""
    from bagel_mcp.sink.publish.trials.engine import EngineError

    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    real = engine.labelled

    def down(kind: str, label: str) -> list[str]:
        raise EngineError("Docker operation failed: container ls")

    monkeypatch.setattr(engine, "labelled", down)
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert restarted.state["recovery_blocked"] is True
    monkeypatch.setattr(engine, "labelled", real)  # back during the collection
    for _ in range(400):
        restarted.tick()
        clock.now += 1
        thread = restarted._collections.get(EXE)
        if thread:
            thread[0].join(5)
    assert restarted.attempt(EXE)["phase"] == "interrupted"
    assert restarted.engine_unavailable is None
    assert restarted.state["recovery_blocked"] is False
    assert restarted.accepting()


def test_the_timer_never_pairs_with_a_stale_container_state(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3 P2: the timer fires between the tick's inspect and its flag check."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    real_conflict = executor._capture_conflict
    fired = []

    def driver_exits_then_timer_fires(attempt: dict) -> bool:
        if not fired:  # after this tick inspected both containers as running
            fired.append(1)
            engine.finish("driver", 3)  # a non-zero exit
            executor._deadline_kill(EXE, names)
        return real_conflict(attempt)

    monkeypatch.setattr(executor, "_capture_conflict", driver_exits_then_timer_fires)
    executor.tick()
    assert executor.attempt(EXE)["phase"] == "running"  # decided next tick, not now
    attempt = finish(executor)
    assert attempt["result"]["exit_class"] == "driver_error"  # never a stale 0


def test_the_timer_is_disarmed_on_a_normal_end(setup: tuple) -> None:
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    finish(executor)
    assert EXE not in executor._timers


def test_a_live_removal_failed_survivor_keeps_its_deadline_kill(setup: tuple) -> None:
    """Round 4 P3: the timer stays armed for a container that could not be removed."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.sticky = True
    engine.finish_driver(0)  # the SUT keeps running and cannot be removed
    attempt = finish(executor)
    assert attempt["result"]["reason"] == "removal_failed"
    assert EXE in executor._timers  # still armed
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    executor._deadline_kill(EXE, names)  # the deadline comes: the survivor is killed
    assert any(a[0] == "kill" for a in engine.calls)
    assert EXE not in executor._deadline_fired  # nothing recorded for an ended attempt


def test_the_fleet_reviewers_stale_snapshot_repro_ends_sut_exited(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet round 3: the timer records the SUT as exited during the tick."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    real_conflict = executor._capture_conflict
    fired = []

    def sut_exits_then_timer_records_it(attempt: dict) -> bool:
        if not fired:  # after this tick inspected both containers as running
            fired.append(1)
            engine.finish("sut", 1)
            executor._deadline_fired[EXE] = {"sut"}
        return real_conflict(attempt)

    monkeypatch.setattr(executor, "_capture_conflict", sut_exits_then_timer_records_it)
    executor.tick()
    assert executor.attempt(EXE)["phase"] == "running"  # re-inspect on the next tick
    assert finish(executor)["result"]["exit_class"] == "sut_exited"


def test_the_timer_counts_only_the_time_left_after_startup(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: a slow start or cgroup attach never extends the wall limit."""
    executor, engine, *_ = setup
    submit(executor, engine)
    executor.attempt(EXE)["run_seconds"] = 10
    run_to(executor, "verified")
    intervals = []
    real_timer = executor_module.threading.Timer

    def recording_timer(interval: float, function: object, args: tuple = ()) -> object:
        intervals.append(interval)
        return real_timer(interval, function, args)

    real_watch = executor._watch

    def slow_watch(*args: object) -> None:
        time.sleep(0.3)  # each container takes a while to attach
        real_watch(*args)

    monkeypatch.setattr(executor_module.threading, "Timer", recording_timer)
    monkeypatch.setattr(executor, "_watch", slow_watch)
    executor.tick()  # verified -> running
    assert intervals and intervals[0] <= 10 - 0.5


def test_the_timer_kills_even_when_the_engine_hangs_on_inspect(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet P3: the pre-kill look is bounded; a hung inspect never holds up the kill."""
    from bagel_mcp.sink.publish.trials.engine import EngineError

    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    timeouts = []

    def hung(kind: str, name: str, timeout: float = 60) -> dict | None:
        timeouts.append(timeout)
        raise EngineError("Docker operation timed out: container inspect")

    monkeypatch.setattr(engine, "inspect", hung)
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    executor._deadline_kill(EXE, names)
    assert timeouts and max(timeouts) <= executor_module.DEADLINE_INSPECT_SECONDS
    assert any(a[0] == "kill" for a in engine.calls)  # killed anyway
    assert executor._deadline_fired[EXE] == set()  # unknown: the timer decides


def test_recovery_stamps_a_commit_whose_stamping_never_ran(setup: tuple) -> None:
    """Stamping follows the commit; a crash in between is finished by recovery."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    attempt = executor.attempt(EXE)
    real_stamp = executor._stamp

    def crash(paths: list, owner: object) -> None:
        raise SystemExit("worker killed after the commit, before stamping")

    executor._stamp = crash
    with pytest.raises(SystemExit):
        executor._collect(EXE, attempt, partial=False)
    executor._stamp = real_stamp
    assert stamped == []
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    finish(restarted)
    assert [p.name for p in stamped[-1][0]] == ["a.txt"]


def test_the_timer_record_is_read_once_per_tick(setup: tuple) -> None:
    """Fleet round 4 repro: the timer fires between two checks of the same tick.

    Both containers are still running when it fires, so it records an empty set. A
    chain that reads the record more than once classifies from the stale (running)
    snapshot and reports ok; reading it once leaves the decision to the next tick.
    """
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]

    class FiresAfterFirstRead(dict):
        armed = True

        def _fire(self) -> None:
            if FiresAfterFirstRead.armed:
                FiresAfterFirstRead.armed = False
                executor._deadline_kill(EXE, names)  # records set(): both were running

        def __contains__(self, key: object) -> bool:
            value = dict.__contains__(self, key)
            self._fire()
            return value

        def get(self, key: object, default: object = None) -> object:
            value = dict.get(self, key, default)
            self._fire()
            return value

    executor._deadline_fired = FiresAfterFirstRead()
    executor.tick()  # the timer fires right after this tick's first read
    assert finish(executor)["result"]["exit_class"] == "timeout"  # never a stale ok


def test_a_container_removed_from_outside_is_deferred_only_once(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 4 P3: the step-based deadline check is still reached."""
    executor, engine, clock, *_ = setup
    submit(executor, engine)
    executor.attempt(EXE)["run_seconds"] = 60
    run_to(executor, "running")
    executor._deadline_fired[EXE] = {"driver"}  # the timer saw the driver exited ...
    driver = next(n for n in engine.containers if n.endswith("-driver"))
    engine.run(["rm", "--force", "--volumes", driver])  # ... then removed from outside
    executor.tick()  # deferred once
    assert executor.attempt(EXE)["phase"] == "running"
    clock.now += 61
    executor.tick()  # not deferred again: the step-based deadline check decides
    assert executor.attempt(EXE)["phase"] == "stopping"
    assert executor.attempt(EXE)["exit_class"] == "timeout"


def test_the_published_collection_path_goes_through_the_commit_decision(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 4 P2-A: a fenced re-collection of a published manifest stamps nothing."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    attempt = executor.attempt(EXE)
    # The crash-after-commit, before-stamping state of an older executor: artifacts and
    # manifest on disk, nothing stamped, scratch still present.
    from bagel_mcp.sink.publish.trials.journal import atomic

    base = executor.root / "executions" / EXE
    (base / "artifacts").mkdir(parents=True)
    (base / "artifacts" / "a.txt").write_text("a")
    atomic(base / "manifest.json", {"files": [{"path": "a.txt"}], "partial": False})
    stamped.clear()
    fence = threading.Event()
    fence.set()  # the attempt was already given up
    with pytest.raises(TimeoutError):
        executor._collect(EXE, attempt, partial=True, fence=fence, lock=threading.Lock())
    assert stamped == []  # nothing stamped
    assert (tmp / "scratch" / EXE / "a.txt").exists()  # nothing deleted


def test_a_failed_stamp_is_a_failed_collection(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 4 P2-B, EXT-105: never executed with unstamped outputs, via the real stamper.

    capture_metadata.stamp_outputs keeps going past a per-file OSError or ValueError
    (that file stays unstamped: not uploadable, fail-safe) and reports the failures;
    the trials stamper turns any into a failed collection, which rolls back every stamp.
    """
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import capture_metadata

    executor, engine, clock, stamped, tmp = setup
    monkeypatch.setattr(settings, "CAPTURE_OWNERSHIP_DIRECTORY", str(tmp / "owners"))
    monkeypatch.setattr(executor, "_stamp", executor_module._stamp_outputs)
    monkeypatch.setattr(executor, "_unstamp", executor_module._unstamp_outputs)
    real_stamp = capture_metadata.stamp

    def stamp(path: Path, owner: object) -> None:
        if Path(path).name == "b.txt":
            raise OSError(5, "Input/output error")
        real_stamp(path, owner)

    monkeypatch.setattr(capture_metadata, "stamp", stamp)
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    (tmp / "scratch" / EXE / "b.txt").write_text("b")
    engine.finish_driver(0)
    attempt = finish(executor, 20)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] == "collect_failed"
    base = executor.root / "executions" / EXE
    assert not (base / "manifest.json").exists()
    assert not capture_metadata.metadata_path(base / "artifacts" / "a.txt").exists()


def test_stamp_outputs_reports_each_failed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXT-105: the batch is not aborted, and the failures are returned."""
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import capture_metadata

    monkeypatch.setattr(settings, "CAPTURE_OWNERSHIP_DIRECTORY", str(tmp_path / "owners"))
    good, bad = tmp_path / "good", tmp_path / "bad"
    good.write_text("g")
    bad.write_text("b")
    real_stamp = capture_metadata.stamp

    def stamp(path: Path, owner: object) -> None:
        if Path(path) == bad:
            raise ValueError("bad")
        real_stamp(path, owner)

    monkeypatch.setattr(capture_metadata, "stamp", stamp)
    owner = {"tenant_id": "t", "robot_id": "r", "installation_id": "i"}
    assert capture_metadata.stamp_outputs([bad, good], owner) == [bad]
    assert capture_metadata.recorded_owner(good) == owner
    with pytest.raises(OSError, match="1 of 2"):
        executor_module._stamp_outputs([bad, good], owner)


def test_the_cap_path_stamps_a_published_collection(setup: tuple) -> None:
    """Round 4 P2-C: a journal from an older executor committed before stamping."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    from bagel_mcp.sink.publish.trials.journal import atomic

    base = executor.root / "executions" / EXE
    (base / "artifacts").mkdir(parents=True)
    (base / "artifacts" / "a.txt").write_text("a")
    atomic(base / "manifest.json", {"files": [{"path": "a.txt"}], "partial": False})
    executor.attempt(EXE)["collect_attempts"] = executor_module.COLLECT_ATTEMPTS
    stamped.clear()
    assert finish(executor)["phase"] == "executed"  # via one detached collection
    assert [p.name for p in stamped[-1][0]] == ["a.txt"] and stamped[-1][1] is not None


def test_recovery_discards_a_late_commit_left_by_a_crash(setup: tuple) -> None:
    """Round 4 P3: commit_timeout journaled, then the worker died before the rollback."""
    executor, engine, clock, stamped, tmp = setup
    from bagel_mcp.sink.publish.trials.journal import atomic

    other = "exe_" + "c" * 32
    executor.state["attempts"][other] = {"phase": "seen", "cancel": None}
    executor._end(executor.attempt(other), "interrupted", {"reason": "commit_timeout"})
    base = executor.root / "executions" / other
    (base / "artifacts").mkdir(parents=True)
    (base / "artifacts" / "a.txt").write_text("a")
    atomic(base / "manifest.json", {"files": [{"path": "a.txt"}], "partial": False})
    stamped.clear()
    make_executor(tmp, engine, executor.profile, stamped, clock)  # recovers
    assert not (base / "artifacts").exists() and not (base / "manifest.json").exists()
    assert stamped and stamped[-1][1] is None  # stamps invalidated


def _unpublished(executor: Executor, execution_id: str, names: list[str]) -> Path:
    """artifacts/ with stamped files and no manifest, as a crash would leave it."""
    final = executor.root / "executions" / execution_id / "artifacts"
    final.mkdir(parents=True)
    for name in names:
        (final / name).write_text(name)
    executor._stamp([final / n for n in names], {"tenant_id": "t"})
    return final


def _invalidated(stamped: list, final: Path, names: list[str]) -> bool:
    """Every file's last stamp carries no owner."""
    last = {}
    for paths, owner in stamped:
        for path in paths:
            last[Path(path)] = owner
    return all(Path(final / n) in last and last[Path(final / n)] is None for n in names)


def test_the_fleet_reviewers_crash_between_stamp_and_manifest_repro(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 5 P2: the last allowed collection stamps, then the worker dies."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    attempt = executor.attempt(EXE)
    attempt["collect_attempts"] = executor_module.COLLECT_ATTEMPTS  # the last one
    attempt["phase"] = "collecting"
    executor.save()
    real_atomic = executor_module.atomic

    def die_before_manifest(path: Path, data: object) -> None:
        if Path(path).name == "manifest.json":
            raise SystemExit("worker killed after stamping, before the manifest")
        real_atomic(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(executor_module, "atomic", die_before_manifest)
        with pytest.raises(SystemExit):
            executor._collect(EXE, attempt, partial=False)
    final = executor.root / "executions" / EXE / "artifacts"
    assert (final / "a.txt").exists() and stamped[-1][1] is not None  # real stamps
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    attempt = finish(restarted)
    assert attempt["result"]["reason"] == "collect_attempts_exhausted"
    assert not final.exists()
    assert _invalidated(stamped, final, ["a.txt"])


def test_recovery_discards_unpublished_artifacts_of_an_in_flight_attempt(
    setup: tuple,
) -> None:
    """Round 5, call site 1: recover() on a non-terminal attempt (terminal ones are
    guaranteed by _end(), and recover() leaves them alone)."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    final = _unpublished(executor, EXE, ["a.txt", "b.txt"])
    make_executor(tmp, engine, executor.profile, stamped, clock)
    assert not final.exists()
    assert _invalidated(stamped, final, ["a.txt", "b.txt"])


def test_the_cap_discards_unpublished_artifacts(setup: tuple) -> None:
    """Round 5, call site 2: the cap path itself, with no restart in between."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    executor.attempt(EXE)["collect_attempts"] = executor_module.COLLECT_ATTEMPTS
    final = _unpublished(executor, EXE, ["a.txt"])
    executor.tick()
    assert executor.attempt(EXE)["result"]["reason"] == "collect_attempts_exhausted"
    assert not final.exists()
    assert _invalidated(stamped, final, ["a.txt"])


def test_a_late_commit_without_a_manifest_is_walked_and_discarded(setup: tuple) -> None:
    """Round 5, call site 3: _discard_late_commit walks the files on disk."""
    executor, engine, clock, stamped, tmp = setup
    other = "exe_" + "c" * 32
    executor.state["attempts"][other] = {"phase": "seen", "cancel": None}
    executor._end(executor.attempt(other), "interrupted", {"reason": "commit_timeout"})
    final = _unpublished(executor, other, ["a.txt", "nested-b.txt"])
    make_executor(tmp, engine, executor.profile, stamped, clock)
    assert not final.exists()
    assert _invalidated(stamped, final, ["a.txt", "nested-b.txt"])


def test_scratch_retained_is_false_when_the_scratch_is_gone(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 5 P3(b): commit, crash before journaling, slow re-stamp past the deadline."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    attempt = executor.attempt(EXE)
    executor._collect(EXE, attempt, partial=False)  # committed, scratch removed
    attempt["phase"] = "collecting"  # the worker died before journaling the finish
    executor.save()
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    stamping, release = threading.Event(), threading.Event()

    def slow_restamp(paths: list, owner: object) -> None:
        if owner is not None:
            stamping.set()
            release.wait(10)

    monkeypatch.setattr(restarted, "_stamp", slow_restamp)
    run_to(restarted, "collecting")
    assert stamping.wait(10)
    thread = restarted._collections[EXE][0]
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + executor_module.COMMIT_GRACE_SECONDS + 2
    restarted.tick()
    attempt = restarted.attempt(EXE)
    release.set()
    thread.join(10)
    assert attempt["result"]["reason"] == "commit_timeout"
    assert attempt["result"]["scratch_retained"] is False  # it no longer existed


def test_the_cap_never_stamps_on_the_worker_thread(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P1: re-stamping a published collection at the cap is detached and bounded."""
    from bagel_mcp.sink.publish.trials.journal import atomic

    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    base = executor.root / "executions" / EXE
    (base / "artifacts").mkdir(parents=True)
    (base / "artifacts" / "a.txt").write_text("a")
    atomic(base / "manifest.json", {"files": [{"path": "a.txt"}], "partial": False})
    executor.attempt(EXE)["collect_attempts"] = executor_module.COLLECT_ATTEMPTS
    stamping, release = threading.Event(), threading.Event()

    def stalled_stamp(paths: list, owner: object) -> None:
        if owner is not None:
            stamping.set()
            release.wait(10)

    monkeypatch.setattr(executor, "_stamp", stalled_stamp)
    began = time.monotonic()
    executor.tick()  # starts the detached collection, returns at once
    assert time.monotonic() - began < 1.0
    assert stamping.wait(10)
    executor.tick()  # the stamp is still stalled: the tick does not wait
    assert time.monotonic() - began < 2.0
    thread = executor._collections[EXE][0]
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + executor_module.COMMIT_GRACE_SECONDS + 2
    executor.tick()
    attempt = executor.attempt(EXE)
    release.set()
    thread.join(10)
    assert attempt["result"]["reason"] == "commit_timeout"  # bounded, not stuck


def test_recovery_never_touches_a_finished_attempts_evidence(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 6 P2-1: a transient manifest read error at startup deletes nothing."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    engine.finish_driver(0)
    assert finish(executor)["phase"] == "executed"
    base = executor.root / "executions" / EXE
    real_load = executor_module.load

    def flaky_load(path: Path) -> object:
        if Path(path).name == "manifest.json":
            raise OSError(5, "Input/output error")
        return real_load(path)

    monkeypatch.setattr(executor_module, "load", flaky_load)
    stamped.clear()
    make_executor(tmp, engine, executor.profile, stamped, clock)  # recovers
    assert (base / "artifacts" / "a.txt").exists() and (base / "manifest.json").exists()
    assert stamped == []  # nothing invalidated


def test_invalidation_never_reads_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 6 P2-2: real hooks; deleting records only, on the tick and in recover()."""
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import capture_metadata

    monkeypatch.setattr(settings, "CAPTURE_OWNERSHIP_DIRECTORY", str(tmp_path / "owners"))
    (tmp_path / "scratch").mkdir()
    (tmp_path / "capture").mkdir()
    (tmp_path / "capture" / "journal.json").write_text(json.dumps(IDLE_JOURNAL))
    engine = FakeEngine(SCHEMA_TEXT)
    engine.cgroup_root = tmp_path / "cgroup"
    profile = TrialProfile.from_config(trials_config(tmp_path))
    owner = {"tenant_id": "t", "robot_id": "r", "installation_id": "i"}

    def build() -> Executor:  # the real stamp and unstamp hooks
        value = Executor(
            tmp_path / "state",
            profile,
            engine,
            owner=lambda: owner,
            tenant=lambda: TENANT,
            chown=lambda *a: None,
            clock=Clock(),
            verify_scratch=lambda *a, **k: None,
        )
        value.recover()
        return value

    executor = build()
    executor.submit(obligation(engine, profile), EXE)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    other = "exe_" + "c" * 32
    executor.state["attempts"][other] = {"phase": "seen", "cancel": None}
    executor._end(executor.attempt(other), "interrupted", {"reason": "commit_timeout"})
    for execution_id in (EXE, other):
        final = executor.root / "executions" / execution_id / "artifacts"
        final.mkdir(parents=True)
        (final / "big.bin").write_bytes(b"x" * 1024)
        capture_metadata.stamp(final / "big.bin", owner)
    executor.attempt(EXE)["collect_attempts"] = executor_module.COLLECT_ATTEMPTS
    executor.save()

    def hashed(*args: object, **kwargs: object) -> str:
        raise AssertionError("invalidation read (hashed) a file")

    monkeypatch.setattr(capture_metadata, "fingerprint", hashed)
    executor.tick()  # the cap ends EXE on the tick thread: _end() discards
    build()  # recover() discards the commit_timeout attempt's late writes
    for execution_id in (EXE, other):
        final = executor.root / "executions" / execution_id / "artifacts"
        assert not final.exists()
        assert not capture_metadata.metadata_path(final / "big.bin").exists()


@pytest.mark.parametrize(
    ("status", "result"),
    [
        ("interrupted", {"reason": "collect_failed", "scratch_retained": True}),
        ("interrupted", {"reason": "collect_timeout", "scratch_retained": True}),
        ("interrupted", {"reason": "collect_attempts_exhausted", "scratch_retained": True}),
        ("interrupted", {"reason": "removal_failed", "scratch_retained": True}),
        ("interrupted", {"started": False}),
        ("rejected", {"reason": "rejected", "detail": "x"}),
        ("cancelled", {"reason": "cancelled"}),
    ],
)
def test_every_ending_without_evidence_leaves_no_valid_stamp(
    setup: tuple, status: str, result: dict
) -> None:
    """The _end() invariant: no terminal attempt keeps a stamp it does not report.

    commit_timeout is the one exception at _end() (storage is hung): its collector
    rolls back once the fence refuses its commit, and recover() discards otherwise;
    test_a_commit_hung_on_storage_ends_commit_timeout asserts no valid stamp remains
    once the hung write is released.
    """
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    final = _unpublished(executor, EXE, ["a.txt", "b.txt"])
    (final.parent / "manifest.json").write_text('{"files": [{"path": "a.txt"}]}')
    executor._end(executor.attempt(EXE), status, result)
    assert not final.exists() and not (final.parent / "manifest.json").exists()
    assert _invalidated(stamped, final, ["a.txt", "b.txt"])


def test_a_crash_during_finishing_published_leaves_no_valid_stamp(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet round 6 repro: one owner stamp is written, then the collection fails."""
    from bagel_mcp.sink.publish.trials.journal import atomic

    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    base = executor.root / "executions" / EXE
    (base / "artifacts").mkdir(parents=True)
    for name in ("a.txt", "b.txt"):
        (base / "artifacts" / name).write_text(name)
    atomic(
        base / "manifest.json",
        {"files": [{"path": "a.txt"}, {"path": "b.txt"}], "partial": False},
    )
    executor.attempt(EXE)["collect_attempts"] = executor_module.COLLECT_ATTEMPTS

    def one_then_fail(paths: list, owner: object) -> None:
        if owner is not None:
            stamped.append(([paths[0]], owner))  # one real owner stamp lands
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(executor, "_stamp", one_then_fail)
    attempt = finish(executor, 20)
    assert attempt["result"]["reason"] in ("collect_failed", "collect_attempts_exhausted")
    assert not (base / "artifacts").exists()
    assert _invalidated(stamped, base / "artifacts", ["a.txt"])


def test_a_sequential_timer_look_never_overrides_the_exit_order(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: the SUT exits between the timer's look at it and its look at the driver."""
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    names = [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    sut = next(n for n in names if n.endswith("-sut"))
    real_inspect = engine.inspect
    looked = []

    def racing(kind: str, name: str, timeout: float = 60) -> dict | None:
        value = real_inspect(kind, name, timeout)
        if name == sut and not looked:  # seen running; then both exit, SUT first
            looked.append(1)
            engine.finish("sut", 1, finished_at="2026-12-09T10:00:00Z")
            engine.finish("driver", 0, finished_at="2026-12-09T10:00:05Z")
        return value

    monkeypatch.setattr(engine, "inspect", racing)
    executor._deadline_kill(EXE, sorted(names, key=lambda n: not n.endswith("-sut")))
    monkeypatch.setattr(engine, "inspect", real_inspect)
    assert executor._deadline_fired[EXE] == {"sut", "driver"}  # order not decided here
    assert finish(executor)["result"]["exit_class"] == "sut_exited"


def test_commit_timeout_does_no_storage_io_on_the_tick(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 7 P2: the tick ends commit_timeout at once while storage stays hung."""
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    hung, release = threading.Event(), threading.Event()
    real_atomic = executor_module.atomic

    def hung_manifest(path: Path, data: object) -> None:
        if Path(path).name == "manifest.json":
            hung.set()
            release.wait(10)
        real_atomic(path, data)

    def hung_unstamp(paths: list) -> None:  # any invalidation on this storage hangs too
        release.wait(10)

    monkeypatch.setattr(executor_module, "atomic", hung_manifest)
    monkeypatch.setattr(executor, "_unstamp", hung_unstamp)
    engine.finish_driver(0)
    run_to(executor, "collecting")
    assert hung.wait(10)
    thread = executor._collections[EXE][0]
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + executor_module.COMMIT_GRACE_SECONDS + 2
    began = time.monotonic()
    executor.tick()
    assert time.monotonic() - began < 1.0  # no discard on the hung storage
    assert executor.attempt(EXE)["result"]["reason"] == "commit_timeout"
    release.set()
    thread.join(10)


def test_unstamp_survives_a_misconfigured_ownership_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Round 7 P3: capture_metadata.directory() can raise ValueError."""
    from bagel_mcp.sink.publish import capture_metadata

    def misconfigured(path: Path) -> Path:
        raise ValueError("CAPTURE_OWNERSHIP_DIRECTORY is not absolute")

    monkeypatch.setattr(capture_metadata, "metadata_path", misconfigured)
    executor_module._unstamp_outputs([tmp_path / "a.txt"])  # must not raise


def _committed_then_crashed(executor: Executor, engine: FakeEngine, tmp: Path) -> Path:
    """A collection committed and removed scratch; the worker died before journaling."""
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    engine.finish_driver(0)
    run_to(executor, "stopped")
    attempt = executor.attempt(EXE)
    executor._collect(EXE, attempt, partial=False)
    attempt["phase"] = "collecting"
    executor.save()
    return executor.root / "executions" / EXE


def _manifest_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    real_load = executor_module.load

    def unavailable(path: Path) -> object:
        if Path(path).name == "manifest.json":
            raise OSError(5, "Input/output error")
        return real_load(path)

    monkeypatch.setattr(executor_module, "load", unavailable)


def test_a_transient_manifest_read_error_never_deletes_a_published_collection(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: unavailable is not unpublished; the attempt finishes with its evidence."""
    executor, engine, clock, stamped, tmp = setup
    base = _committed_then_crashed(executor, engine, tmp)
    with monkeypatch.context() as patch:
        _manifest_unavailable(patch)
        restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert (base / "artifacts" / "a.txt").exists() and (base / "manifest.json").exists()
    attempt = finish(restarted)
    assert [f["path"] for f in attempt["result"]["files"]] == ["a.txt"]


def test_a_persistently_unavailable_manifest_ends_without_deleting_files(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap and the _end() invariant never treat unavailable as unpublished."""
    executor, engine, clock, stamped, tmp = setup
    base = _committed_then_crashed(executor, engine, tmp)
    _manifest_unavailable(monkeypatch)
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    attempt = finish(restarted, 30)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] in ("collect_failed", "collect_attempts_exhausted")
    assert (base / "artifacts" / "a.txt").exists() and (base / "manifest.json").exists()


def test_recovery_retries_a_discard_skipped_on_an_unavailable_manifest(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXT-108: an end that could not read the manifest leaves no valid stamp for good."""
    executor, engine, clock, stamped, tmp = setup
    base = _committed_then_crashed(executor, engine, tmp)
    with monkeypatch.context() as patch:
        _manifest_unavailable(patch)
        restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
        attempt = finish(restarted, 30)
        assert "files" not in attempt["result"]
        assert attempt["discard_pending"] is True
        # Still unreadable at the next start: nothing is deleted, the retry stays owed.
        again = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert (base / "artifacts" / "a.txt").exists() and (base / "manifest.json").exists()
    assert again.attempt(EXE)["discard_pending"] is True
    stamped.clear()
    healthy = make_executor(tmp, engine, executor.profile, stamped, clock)
    assert not (base / "artifacts").exists() and not (base / "manifest.json").exists()
    assert [(p.name, owner) for paths, owner in stamped for p in paths] == [("a.txt", None)]
    assert "discard_pending" not in healthy.attempt(EXE)
    assert healthy.attempt(EXE)["phase"] == "interrupted"


def test_a_published_collection_survives_a_transient_restamp_failure(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXT-112: committed, scratch removed, crash: the re-stamp is retried, not rolled back."""
    executor, engine, clock, stamped, tmp = setup
    base = _committed_then_crashed(executor, engine, tmp)
    assert not (tmp / "scratch" / EXE).exists()  # nothing to collect again from
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    monkeypatch.setattr(executor_module, "RESTAMP_BACKOFF_SECONDS", (0.0, 0.0))
    failures = [OSError(5, "Input/output error"), OSError(5, "Input/output error")]

    def flaky(paths: list, owner: object) -> None:
        if owner is not None and failures:
            raise failures.pop()
        stamped.append((paths, owner))

    monkeypatch.setattr(restarted, "_stamp", flaky)
    attempt = finish(restarted)
    assert not failures
    assert [f["path"] for f in attempt["result"]["files"]] == ["a.txt"]
    assert (base / "artifacts" / "a.txt").exists() and (base / "manifest.json").exists()


def test_a_persistent_restamp_failure_still_rolls_back(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXT-112: the retries are bounded; the published path still never commits unstamped."""
    executor, engine, clock, stamped, tmp = setup
    base = _committed_then_crashed(executor, engine, tmp)
    restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
    monkeypatch.setattr(executor_module, "RESTAMP_BACKOFF_SECONDS", (0.0, 0.0))
    calls = []

    def broken(paths: list, owner: object) -> None:
        if owner is not None and paths:  # later fresh collections find no scratch
            calls.append(paths)
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(restarted, "_stamp", broken)
    attempt = finish(restarted, 20)
    assert len(calls) == len(executor_module.RESTAMP_BACKOFF_SECONDS) + 1
    assert attempt["phase"] == "interrupted"  # a recovered attempt: partial at best
    assert not attempt["result"].get("files")  # the unstamped collection was rolled back
    assert not (base / "artifacts" / "a.txt").exists()


def test_an_idle_tick_retries_an_owed_discard(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXT-123: an owed discard is retried while idle, not only at the next start."""
    executor, engine, clock, stamped, tmp = setup
    base = _committed_then_crashed(executor, engine, tmp)
    with monkeypatch.context() as patch:
        _manifest_unavailable(patch)
        restarted = make_executor(tmp, engine, executor.profile, stamped, clock)
        attempt = finish(restarted, 30)
        assert attempt["discard_pending"] is True
        clock.now += executor_module.DISCARD_RETRY_SECONDS + 1
        restarted.tick()  # idle, but still unreadable: nothing is deleted
    assert (base / "artifacts" / "a.txt").exists() and (base / "manifest.json").exists()
    assert attempt["discard_pending"] is True
    restarted.tick()  # readable again, but within the retry interval: not yet
    assert (base / "artifacts" / "a.txt").exists()
    clock.now += executor_module.DISCARD_RETRY_SECONDS + 1
    with monkeypatch.context() as patch:
        patch.setattr(restarted, "in_flight", lambda: True)
        restarted.tick()  # never while a trial is in flight
    assert (base / "artifacts" / "a.txt").exists()
    stamped.clear()
    restarted.tick()
    assert not (base / "artifacts").exists() and not (base / "manifest.json").exists()
    assert [(p.name, owner) for paths, owner in stamped for p in paths] == [("a.txt", None)]
    assert "discard_pending" not in restarted.attempt(EXE)
    assert "discard_pending" not in json.loads(restarted.path.read_text())["attempts"][EXE]


def test_status_never_raises(setup: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3: Path.exists() raises PermissionError on 3.10 and 3.11."""
    executor, engine, clock, stamped, tmp = setup
    other = "exe_" + "c" * 32
    _retain(executor, tmp, other, 1000)

    def denied(self: Path) -> bool:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "exists", denied)
    status = executor.status()
    assert [r["execution_id"] for r in status["retained_scratch"]] == [other]  # unknown kept


@pytest.mark.parametrize("uid", [65532, 65531, 65534, 65533])
def test_shared_image_uids_are_refused(tmp_path: Path, uid: int) -> None:
    with pytest.raises(ValueError, match="nonroot"):
        TrialProfile.from_config(trials_config(tmp_path, sandbox_uid=uid))


def test_owner_has_a_single_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp.sink.publish import capture_metadata
    from bagel_mcp.sink.publish.trials import executor as module

    seen = []

    def current_owner(directory: Path | None = None) -> dict:
        seen.append(directory)
        return {"tenant_id": "t", "robot_id": "r", "installation_id": "i"}

    monkeypatch.setattr(capture_metadata, "current_owner", current_owner)
    assert module._current_owner(tmp_path / "identity")["installation_id"] == "i"
    assert seen == [tmp_path / "identity"]


def test_capture_metadata_current_owner_reads_the_given_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import capture_metadata

    seen = []

    def load(directory: Path) -> object:
        seen.append(Path(directory))
        return SimpleNamespace(tenant="t", robot_id="r", installation_id="i")

    monkeypatch.setattr(capture_metadata, "load_identity", load)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "default"))
    assert capture_metadata.current_owner(tmp_path / "given")["tenant_id"] == "t"
    assert capture_metadata.current_owner()["robot_id"] == "r"
    assert seen == [tmp_path / "given", tmp_path / "default"]
