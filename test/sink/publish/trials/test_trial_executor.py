"""Detached trial executor and isolation profile, against an in-memory engine.

The real-engine proof (runsc, hostile driver and SUT, network reachability, PID and
memory limits) is in test_trial_isolation_engine.py and runs in the trial-isolation
CI job.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.trials import contract, isolation
from bagel_mcp.sink.publish.trials import executor as executor_module
from bagel_mcp.sink.publish.trials.executor import Executor, capture_idle, classify
from bagel_mcp.sink.publish.trials.profile import TrialProfile
from test.sink.publish.trials.fake_engine import DRIVER, SOFTWARE, FakeEngine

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
    executor, engine, *_ = setup
    submit(executor, engine)
    run_to(executor, "running")
    engine.sticky = True
    engine.finish_driver(0)
    attempt = finish(executor)
    assert attempt["phase"] == "executed"
    assert attempt["result"]["removal_failed"] is True
    assert executor.state["recovery_blocked"] is True
    assert not executor.in_flight()


def test_collection_failure_retries_into_a_fresh_directory(
    setup: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor, engine, clock, stamped, tmp = setup
    submit(executor, engine)
    run_to(executor, "running")
    (tmp / "scratch" / EXE / "a.txt").write_text("a")
    real = executor._collect
    calls = []

    def flaky(execution_id: str, attempt: dict, *, partial: bool, fence: object = None) -> dict:
        calls.append(1)
        if len(calls) == 1:
            base = executor.root / "executions" / execution_id
            (base / "artifacts.partial-x").mkdir(parents=True)
            (base / "artifacts.partial-x" / "a.txt").write_text("stale")
            raise OSError(28, "No space left on device")
        return real(execution_id, attempt, partial=partial, fence=fence)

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
    assert restarted.attempt(EXE)["phase"] == "stopped"  # collected on later ticks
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
    restarted.tick()  # starts the detached collection
    assert started.wait(5)
    restarted.tick()  # still collecting: returns without waiting
    restarted.preempt("rollback")  # application delivery proceeds
    assert time.monotonic() - began < 2
    assert restarted.attempt(EXE)["phase"] == "collecting"
    clock.now += executor_module.COLLECT_TIMEOUT_SECONDS + 1
    restarted.tick()
    attempt = restarted.attempt(EXE)
    assert attempt["phase"] == "interrupted"
    assert attempt["result"]["reason"] == "collect_timeout"
    assert attempt["result"]["started"] is True
    release.set()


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
