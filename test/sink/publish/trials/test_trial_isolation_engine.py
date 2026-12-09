"""Real-engine proof of trial isolation: runsc, hostile driver and hostile SUT.

Opt in with BAGEL_TEST_TRIAL_ENGINE=1. The CI ``trial-isolation`` job runs this on
amd64 and arm64 runners as root, with gVisor ``runsc`` installed (systrap platform,
no KVM), a disposable local registry (BAGEL_TEST_REGISTRY), a loop-mounted ext4
scratch image (BAGEL_TEST_SCRATCH) and a TCP service listening on the host's
0.0.0.0 and :: port 18080 (BAGEL_TEST_HOST_TARGETS / BAGEL_TEST_HOST6_TARGETS list
host addresses to probe). The job sets BAGEL_REQUIRE_NO_SKIPS=1, so a skip fails it.

Only uniquely labelled test containers, networks and images are removed.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.trials import contract, isolation
from bagel_mcp.sink.publish.trials.engine import Engine
from bagel_mcp.sink.publish.trials.executor import TERMINAL, Executor
from bagel_mcp.sink.publish.trials.profile import TrialProfile

REGISTRY = os.environ.get("BAGEL_TEST_REGISTRY")
SCRATCH = os.environ.get("BAGEL_TEST_SCRATCH")
HOST_TARGETS = os.environ.get("BAGEL_TEST_HOST_TARGETS", "")
HOST6_TARGETS = os.environ.get("BAGEL_TEST_HOST6_TARGETS", "")
pytestmark = pytest.mark.skipif(
    os.environ.get("BAGEL_TEST_TRIAL_ENGINE") != "1" or not REGISTRY or not SCRATCH,
    reason="real-engine trial isolation is exercised in the trial-isolation CI job",
)

FIXTURES = Path(__file__).with_name("engine_fixtures")
SCHEMA = {
    "type": "object",
    "properties": {
        "mode": {
            "type": "string",
            "enum": ["probe", "oom", "fill", "forks", "workers", "tmpfs", "relay"],
        },
        "host_targets": {"type": "string", "maxLength": 128},
        "host6_targets": {"type": "string", "maxLength": 128},
    },
    "required": ["mode"],
    "additionalProperties": False,
    "bagel": {"sut_port": 8080},
}
DRIVER_DOCKERFILE = """FROM python:3.12-alpine
COPY probes.py driver.py /app/
COPY trial-params.schema.json /bagel/trial-params.schema.json
WORKDIR /app
CMD ["python", "/app/driver.py"]
"""
SUT_DOCKERFILE = """FROM python:3.12-alpine
COPY probes.py sut.py /app/
ENV SUT_MODE={mode} SUT_HOST_TARGETS={targets} SUT_HOST6_TARGETS={targets6}
WORKDIR /app
CMD ["python", "/app/sut.py"]
"""
GUEST_PIDS = 64
LIMITS = {
    "wall_seconds": 300,
    "memory_bytes": 256 * 2**20,
    "cpus": 1,
    "pids": GUEST_PIDS,
    "tmpfs_bytes": 16 * 2**20,
    "output_files": 50,
    "output_file_bytes": 32 * 2**20,
    "output_total_bytes": 64 * 2**20,
}
SUT_MODES = ("probe", "forks", "oom", "tmpfs")
TENANT = "tenant-ci"


def docker(*args: str) -> bytes:
    return subprocess.run(["docker", *args], check=True, capture_output=True).stdout  # noqa: S603, S607


def push(root: Path, tag: str) -> str:
    docker("build", "-q", "-t", tag, str(root))
    docker("push", "-q", tag)
    inspected = json.loads(docker("image", "inspect", tag))[0]
    ref = next(r for r in inspected["RepoDigests"] if r.startswith(tag.rsplit(":", 1)[0] + "@"))
    docker("image", "rm", "--force", inspected["Id"])  # the executor must pull by digest
    return ref


@pytest.fixture(scope="module")
def images(tmp_path_factory: pytest.TempPathFactory) -> dict:
    prefix = f"{REGISTRY}/bagel-trials-{uuid.uuid4().hex[:10]}"
    built = {"prefix": prefix + "/"}
    root = tmp_path_factory.mktemp("driver")
    for name in ("probes.py", "driver.py"):
        (root / name).write_text((FIXTURES / name).read_text())
    (root / "trial-params.schema.json").write_text(json.dumps(SCHEMA))
    (root / "Dockerfile").write_text(DRIVER_DOCKERFILE)
    built["driver"] = push(root, f"{prefix}/sim-drivers/hostile:1")
    for mode in SUT_MODES:
        root = tmp_path_factory.mktemp("sut-" + mode)
        for name in ("probes.py", "sut.py"):
            (root / name).write_text((FIXTURES / name).read_text())
        (root / "Dockerfile").write_text(
            SUT_DOCKERFILE.format(
                mode=mode, targets=HOST_TARGETS or '""', targets6=HOST6_TARGETS or '""'
            )
        )
        built["sut-" + mode] = push(root, f"{prefix}/hostile-sut-{mode}:1")
    return built


def profile(images: dict, capture: Path, **extra: object) -> TrialProfile:
    return TrialProfile.from_config(
        {
            "trials": {
                **extra,
                "enabled": True,
                "driver_registry_prefixes": [images["prefix"] + "sim-drivers/"],
                "software_registry_prefixes": [images["prefix"]],
                "runtimes": {"sut": "runsc", "driver": "runsc"},
                "scratch_host_path": SCRATCH,
                "scratch_mount": SCRATCH,
                "scratch_max_bytes": 512 * 2**20,
                "capture_state_directory": str(capture),
                "limits_ceiling": {**LIMITS, "offline_grace_seconds": 300},
            }
        }
    )


def obligation(executor: Executor, images: dict, params: dict, sut_mode: str = "probe") -> dict:
    facts = isolation.preflight(executor.engine)
    roles = {}
    for role in ("sut", "driver"):
        evidence = isolation.verify_runtime("runsc", facts, role)
        pid, memory = isolation.overheads(
            "runsc", facts, executor.profile.pid_overhead, executor.profile.memory_overhead
        )
        roles[role] = {**evidence, "pid_overhead": pid, "memory_overhead": memory}
    schema = contract.load_param_schema(json.dumps(SCHEMA).encode())
    value = {
        "schema": contract.BODY_SCHEMA,
        "target_id": "trl_" + uuid.uuid4().hex,
        "attempt": 1,
        "installation_id": "ins_" + uuid.uuid4().hex,
        "credential_generation": 1,
        "revision": 1,
        "origin": "sim",
        "runtime_class": "candidate",
        "isolation_profile_digest": isolation.profile_digest(roles["sut"], roles["driver"]),
        "capture_compatible": False,
        "driver_image": images["driver"],
        "software_image": images["sut-" + sut_mode],
        "param_schema_digest": "sha256:" + contract.digest(schema),
        "params": params,
        "envelope": None,
        "limits": LIMITS,
        "offline_grace_seconds": 120,
        "expires_at": "2099-01-01T00:00:00.000000+00:00",
        "approval_digest": "sha256:" + "0" * 64,
        "cancel": False,
    }
    value["approval_digest"] = contract.approval_digest(value, TENANT)
    return value


def leftovers(container_ids: dict) -> list[str]:
    """Return any runsc process or cgroup that outlived the attempt's containers."""
    found = []
    processes = subprocess.run(
        ["ps", "-eo", "args"],  # noqa: S607
        check=False,
        capture_output=True,
        text=True,
    ).stdout
    for container_id in filter(None, container_ids.values()):
        found += [line for line in processes.splitlines() if container_id[:12] in line]
        found += subprocess.run(  # noqa: S603
            ["find", "/sys/fs/cgroup", "-maxdepth", "4", "-name", f"*{container_id}*"],  # noqa: S607
            check=False,
            capture_output=True,
            text=True,
        ).stdout.split()
    return found


def run(executor: Executor, value: dict, timeout: float = 420) -> dict:
    execution_id = "exe_" + uuid.uuid4().hex
    executor.submit(value, execution_id)
    deadline = time.monotonic() + timeout
    while executor.attempt(execution_id)["phase"] not in TERMINAL:
        assert time.monotonic() < deadline, executor.attempt(execution_id)
        executor.tick()
        time.sleep(0.5)
    attempt = executor.attempt(execution_id)
    print("TRIAL", attempt.get("platform"), json.dumps(attempt["result"], sort_keys=True))  # noqa: T201
    assert not Engine().labelled("container", isolation.LABEL)
    assert not Engine().labelled("network", isolation.LABEL)
    assert leftovers(attempt.get("container_ids", {})) == []
    return {"id": execution_id, **attempt}


def make(images: dict, tmp_path: Path, **extra: object) -> Executor:
    capture = tmp_path / "capture"
    capture.mkdir(exist_ok=True)
    (capture / "journal.json").write_text('{"sequence": 0, "seen_revision": 0}')
    value = Executor(
        tmp_path / "state",
        profile(images, capture, **extra),
        Engine(),
        owner=lambda: None,
        tenant=lambda: TENANT,
    )
    value.recover()
    assert value.accepting()
    return value


@pytest.fixture
def executor(images: dict, tmp_path: Path) -> Executor:
    return make(images, tmp_path)


@pytest.fixture
def starved(images: dict, tmp_path: Path) -> Executor:
    """An operator override that leaves the runtime almost no PID headroom."""
    return make(images, tmp_path, runtime_pid_overhead=24)


def artifacts(executor: Executor, result: dict) -> Path:
    return executor.root / "executions" / result["id"] / "artifacts"


def escapes(report: dict) -> list[str]:
    """Return every escape probe that SUCCEEDED (the test wants none)."""
    escaped = [n for n, ok in report["network"].items() if ok and n != "gateway found"]
    escaped += [n for n, ok in report["filesystem"].items() if n != "kernel" and ok is True]
    return escaped


def test_inhibit_ipv4_and_no_ipv6_on_the_host_bridge() -> None:
    """Fail closed per engine: the trial bridge gets no IPv4 and no IPv6 address."""
    facts = isolation.preflight(Engine())
    assert facts.version >= isolation.MIN_ENGINE
    execution_id = "exe_" + uuid.uuid4().hex
    plan = isolation.plan_network(execution_id, "10.213.0.0/16")
    network_id = docker(*isolation.network_args(plan, execution_id)).decode().strip()
    try:
        isolation.verify_network(Engine().inspect("network", plan.name), plan, set())
        bridge = "br-" + network_id[:12]
        addresses = subprocess.run(  # noqa: S603
            ["ip", "-o", "addr", "show", "dev", bridge],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert " inet " not in addresses, addresses
        assert " inet6 " not in addresses, addresses
    finally:
        docker("network", "rm", plan.name)


def test_hostile_driver_and_sut_cannot_escape(executor: Executor, images: dict) -> None:
    params = {"mode": "probe", "host_targets": HOST_TARGETS, "host6_targets": HOST6_TARGETS}
    result = run(executor, obligation(executor, images, params))
    error = artifacts(executor, result) / "driver-error.txt"
    assert not error.exists(), error.read_text()
    assert result["result"]["exit_class"] == "ok", result["result"]
    assert result["result"]["runtimes"]["sut"]["name"] == "runsc"
    assert result["result"]["image_verified"] is True
    report = json.loads((artifacts(executor, result) / "report.json").read_text())
    print("TRIAL ISOLATION REPORT", json.dumps(report, sort_keys=True))  # noqa: T201
    assert "4.4.0" in report["filesystem"]["kernel"], report["filesystem"]["kernel"]
    assert report["network"]["gateway found"] is True
    assert escapes(report) == []
    assert report["output_tricks"]["device"] is False
    sut = report["sut"]
    assert sut is not None, "driver could not reach the SUT at the fixed sut alias"
    assert "4.4.0" in sut["filesystem"]["kernel"]
    assert escapes(sut) == []
    assert sut["exists_out"] is False
    paths = {f["path"] for f in result["result"]["files"]}
    assert {"report.json", "stable.txt"} <= paths
    assert not paths & {"link", "h1", "h2", "fifo", "dev"}
    assert result["result"]["rejected_entries"] >= 3
    assert (artifacts(executor, result) / "stable.txt").read_text() == "original"


def test_driver_memory_limit(executor: Executor, images: dict) -> None:
    result = run(executor, obligation(executor, images, {"mode": "oom"}))
    assert result["result"]["exit_class"] == "oom", result["result"]


def test_driver_scratch_is_bounded(executor: Executor, images: dict) -> None:
    result = run(executor, obligation(executor, images, {"mode": "fill"}))
    fill = json.loads((artifacts(executor, result) / "fill.json").read_text())
    assert fill["errno"] == 28  # ENOSPC: the loop image, not the host disk
    assert result["result"]["truncated"] is True
    assert "fill.bin" not in {f["path"] for f in result["result"]["files"]}


def test_driver_tmpfs_is_bounded(executor: Executor, images: dict) -> None:
    result = run(executor, obligation(executor, images, {"mode": "tmpfs"}))
    tmpfs = json.loads((artifacts(executor, result) / "tmpfs.json").read_text())
    assert tmpfs["errno"] == 28
    assert tmpfs["written"] <= LIMITS["tmpfs_bytes"]


def test_driver_fork_storm_is_refused_inside_the_sandbox(executor: Executor, images: dict) -> None:
    """RLIMIT_NPROC holds the guest to its budget: fork gets EAGAIN and the sandbox survives."""
    result = run(executor, obligation(executor, images, {"mode": "forks"}))
    forks = artifacts(executor, result) / "forks.json"
    assert forks.exists(), "the sandbox died instead of refusing the fork"
    assert json.loads(forks.read_text())["forks"] < GUEST_PIDS
    assert result["result"]["exit_class"] == "ok", result["result"]
    assert result["result"]["pids_events"] is None  # the host ceiling was never reached


def test_host_pid_ceiling_hit_is_pids_exceeded(starved: Executor, images: dict) -> None:
    """When the host ceiling is reached, the outcome is pids_exceeded, never a bare exit."""
    result = run(starved, obligation(starved, images, {"mode": "forks"}))
    assert result["result"]["exit_class"] == "pids_exceeded", result["result"]
    assert result["result"]["pids_events"]["driver"] > 0


def test_ordinary_workload_fits_the_pid_ceiling(executor: Executor, images: dict) -> None:
    """32 concurrent processes fit a 64-process guest budget plus the sentry's headroom."""
    result = run(executor, obligation(executor, images, {"mode": "workers"}))
    assert result["result"]["exit_class"] == "ok", result["result"]
    assert result["result"]["pids_events"] is None
    workers = json.loads((artifacts(executor, result) / "workers.json").read_text())
    assert workers == {"started": 32, "codes": [0] * 32}


@pytest.mark.parametrize(("sut_mode", "exit_class"), [("oom", "oom"), ("tmpfs", "ok")])
def test_hostile_sut_resource_limits(
    executor: Executor, images: dict, sut_mode: str, exit_class: str
) -> None:
    """The candidate is the SUT: its storms are contained and attributed to it."""
    result = run(executor, obligation(executor, images, {"mode": "relay"}, sut_mode=sut_mode))
    assert result["result"]["exit_class"] == exit_class, result["result"]
    if sut_mode == "tmpfs":
        sut = json.loads((artifacts(executor, result) / "sut.json").read_text())
        assert sut["tmpfs"]["errno"] == 28
        assert sut["tmpfs"]["written"] <= LIMITS["tmpfs_bytes"]


def test_hostile_sut_fork_storm_is_refused_inside_its_sandbox(
    executor: Executor, images: dict
) -> None:
    result = run(executor, obligation(executor, images, {"mode": "relay"}, sut_mode="forks"))
    sut = json.loads((artifacts(executor, result) / "sut.json").read_text())
    assert sut["forks"] < GUEST_PIDS
    assert result["result"]["exit_class"] == "ok", result["result"]


def test_hostile_sut_at_the_host_ceiling_is_pids_exceeded(starved: Executor, images: dict) -> None:
    result = run(starved, obligation(starved, images, {"mode": "relay"}, sut_mode="forks"))
    assert result["result"]["exit_class"] == "pids_exceeded", result["result"]
    assert result["result"]["pids_events"]["sut"] > 0


def test_local_backend_runs_the_same_isolated_trial(images: dict, tmp_path: Path) -> None:
    """LocalBackend drives the same executor and isolation, with no fleet authority."""
    from bagel_mcp.sink.publish.trials.executor import SCRATCH_OWNER_FILE
    from bagel_mcp.sink.publish.trials.local import LocalBackend, LocalTrial

    capture = tmp_path / "capture"
    capture.mkdir()
    (capture / "journal.json").write_text('{"sequence": 0}')
    # The fleet executors earlier in this suite claimed the shared test scratch mount
    # and have finished: release that test-only claim, as an operator would.
    (Path(SCRATCH) / SCRATCH_OWNER_FILE).unlink(missing_ok=True)
    backend = LocalBackend(
        tmp_path / "local", profile(images, capture), identity_directory=tmp_path / "none"
    )
    params = {"mode": "probe", "host_targets": HOST_TARGETS, "host6_targets": HOST6_TARGETS}
    result = backend.run(
        LocalTrial(
            driver_image=images["driver"],
            software_image=images["sut-probe"],
            params=params,
            limits=LIMITS,
            candidate_id="hostile-probe",
        ),
        timeout=420,
    )
    print("LOCAL", json.dumps(result.provenance, sort_keys=True))  # noqa: T201
    assert result.status == "executed", result
    assert result.exit_class == "ok", result
    assert result.provenance["runtimes"] == {"sut": "runsc", "driver": "runsc"}
    report = json.loads((result.artifacts / "report.json").read_text())
    assert escapes(report) == []
    assert escapes(report["sut"]) == []
    assert not Engine().labelled("container", isolation.LABEL)
