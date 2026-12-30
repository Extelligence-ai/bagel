"""LocalBackend: the developer simulator adapter over the isolated executor."""

from __future__ import annotations

import ast
import json
import socket
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.trials import local
from bagel_mcp.sink.publish.trials.isolation import IsolationError
from bagel_mcp.sink.publish.trials.local import LocalBackend, LocalTrial, validate_provenance
from bagel_mcp.sink.publish.trials.profile import TrialProfile
from test.sink.publish.trials.fake_engine import DRIVER, SOFTWARE, FakeEngine
from test.sink.publish.trials.test_trial_executor import (
    CEILING,
    SCHEMA_TEXT,
    TENANT,
    trials_config,
)

# Outputs must fit in the configured scratch (1 GiB in trials_config): scratch_full.
LIMITS = {
    **{k: v for k, v in CEILING.items() if k != "offline_grace_seconds"},
    "wall_seconds": 600,
    "output_total_bytes": 2**29,
}
PACKAGE = Path(local.__file__).parent


class AutoFinish(FakeEngine):
    """The driver writes one output and exits as soon as it starts."""

    def __init__(self, schema: str, scratch: Path, exit_code: int = 0) -> None:
        super().__init__(schema)
        self.scratch = scratch
        self.exit_code = exit_code

    def run(self, args: list[str], *, timeout: float = 60, check: bool = True) -> bytes:
        out = super().run(args, timeout=timeout, check=check)
        if args[0] == "start" and args[1].endswith("-driver"):
            execution = next(self.scratch.iterdir())
            (execution / "result.json").write_text('{"pick_success": 1}')
            self.finish_driver(self.exit_code)
        return out


class SuccessScorer:
    name = "pick_success"

    def score(self, artifacts: Path, manifest: dict) -> dict[str, float]:
        return {"pick_success": json.loads((artifacts / "result.json").read_text())["pick_success"]}


def trial(**changes: object) -> LocalTrial:
    values = {
        "driver_image": DRIVER,
        "software_image": SOFTWARE,
        "params": {"grip_force": 12.5, "approach": "top"},
        "limits": LIMITS,
        "candidate_id": "grip-v2",
    }
    values.update(changes)
    return LocalTrial(**values)


def backend(tmp_path: Path, engine: FakeEngine, **kwargs: object) -> LocalBackend:
    (tmp_path / "scratch").mkdir(exist_ok=True)
    (tmp_path / "capture").mkdir(exist_ok=True)
    (tmp_path / "capture" / "journal.json").write_text('{"sequence": 0}')
    engine.cgroup_root = tmp_path / "cgroup"
    return LocalBackend(
        tmp_path / "local",
        TrialProfile.from_config(trials_config(tmp_path)),
        engine,
        sleep=kwargs.pop("sleep", lambda seconds: None),
        chown=lambda *args: None,
        verify_scratch=lambda *args, **kwargs: None,
        identity_directory=kwargs.pop("identity_directory", tmp_path / "no-identity"),
        **kwargs,
    )


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("LocalBackend must not open network connections")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)

    def no_owner() -> None:
        raise AssertionError("LocalBackend must not consult enrollment")

    monkeypatch.setattr("bagel_mcp.sink.publish.capture_metadata.current_owner", no_owner)
    monkeypatch.setattr("bagel_mcp.sink.publish.capture_metadata.stamp_outputs", no_owner)


def test_local_end_to_end_sim_trial(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    result = backend(tmp_path, engine, scorer=SuccessScorer()).run(trial())
    assert result.status == "executed"
    assert result.exit_class == "ok"
    assert (result.artifacts / "result.json").exists()
    assert result.scores == {
        "scorer": "pick_success",
        "values": {"pick_success": 1},
        "score_of_record": False,
    }
    provenance = result.provenance
    assert provenance["origin"] == "local-dev"
    assert provenance["run_id"].startswith("local:")
    assert provenance["candidate_id"] == "grip-v2"
    assert provenance["runtimes"] == {"sut": "runsc", "driver": "runsc"}
    assert provenance["score_of_record"] is False
    record = json.loads(
        (tmp_path / "local" / "records" / f"{result.execution_id}.json").read_text()
    )
    assert record["provenance"] == provenance
    assert not engine.containers and not engine.networks


def test_same_isolation_runs_the_sut_under_runsc(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    backend(tmp_path, engine).run(trial())
    creates = [a for a in engine.calls if a[0] == "create" and "--runtime" in a]
    sut = next(a for a in creates if a[a.index("--name") + 1].endswith("-sut"))
    assert sut[sut.index("--runtime") + 1] == "runsc"
    assert "--internal" in next(a for a in engine.calls if a[:2] == ["network", "create"])


def test_refuses_when_runsc_is_missing(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    engine.runtimes = {"runc": {"path": "runc"}}
    with pytest.raises(IsolationError, match="runsc is not installed"):
        backend(tmp_path, engine).run(trial())
    assert not any(a[0] == "start" for a in engine.calls)


def test_refuses_when_inspect_does_not_match(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    engine.tamper = lambda c: c["HostConfig"].update(Privileged=True)
    result = backend(tmp_path, engine).run(trial())
    assert result.status == "rejected"
    assert result.exit_class is None
    assert result.scores is None
    assert not any(a[0] == "start" for a in engine.calls)


def test_refuses_without_inhibit_ipv4(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    engine.network_inhibit = None
    result = backend(tmp_path, engine).run(trial())
    assert result.status == "rejected"


def test_failed_trial_is_not_scored(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch", exit_code=3)
    result = backend(tmp_path, engine, scorer=SuccessScorer()).run(trial())
    assert result.exit_class == "driver_error"
    assert result.scores is None


def test_local_obligation_carries_the_sentinel_and_the_fleet_refuses_it(
    tmp_path: Path, no_network: None
) -> None:
    import hashlib

    from bagel_mcp.sink.publish.trials.executor import LOCAL_APPROVAL_SENTINEL, Executor

    assert LOCAL_APPROVAL_SENTINEL == "sha256:" + hashlib.sha256(b"bagel-local-dev").hexdigest()
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    local_backend = backend(tmp_path, engine)
    value = local_backend.obligation(trial())
    assert value["approval_digest"] == LOCAL_APPROVAL_SENTINEL
    fleet = Executor(
        tmp_path / "fleet",
        local_backend.executor.profile,
        engine,
        tenant=lambda: "tenant",
        verify_scratch=lambda *a, **k: None,
    )
    with pytest.raises(ValueError, match="never admitted from the fleet"):
        fleet.submit(value, "exe_" + "1" * 32)
    other = {**value, "approval_digest": "sha256:" + "0" * 64}
    with pytest.raises(ValueError, match="only local-dev"):
        local_backend.executor.submit(other, "exe_" + "2" * 32)


@pytest.mark.parametrize(
    "changes",
    [
        {"candidate_id": "Grip V2!"},
        {"candidate_id": ""},
        {"trial_id": "tgt_" + "1" * 32},
    ],
)
def test_typed_ids_are_validated(changes: dict) -> None:
    with pytest.raises(ValueError):
        trial(**changes)


def test_provenance_is_closed(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    record = dict(backend(tmp_path, engine).run(trial()).provenance)
    validate_provenance(record)
    with pytest.raises(ValueError, match="exactly the documented fields"):
        validate_provenance({**record, "context": {"experiment": "x"}})
    with pytest.raises(ValueError, match="score of record"):
        validate_provenance({**record, "score_of_record": True})


TRIAL_MODULES = sorted(p.name for p in PACKAGE.glob("*.py"))
FORBIDDEN = (
    "httpx",
    "bagel_mcp.sink.publish.delivery.main",
    "bagel_mcp.sink.publish.uploads",
    "bagel_mcp.sink.publish.applications",
    "bagel_mcp.sink.publish.pairing",
    "bagel_mcp.sink.publish.pairing_ui",
    "bagel_mcp.sink.publish.mqtt",
    "bagel_mcp.sink.publish.control",
    "bagel_mcp.sink.publish.service",
    "bagel_mcp.sink.publish.connect",
    "bagel_mcp.pipeline.tasks.upload",
)
IDENTITY = ("bagel_mcp.sink.publish.identity", "bagel_mcp.sink.publish.capture_metadata")
# The fleet executor's default owner/tenant/stamp hooks read the enrolled identity
# lazily; LocalBackend replaces all three. Nothing else may touch identity code.
IDENTITY_HOOKS = {"_current_owner", "_enrolled_tenant", "_stamp_outputs", "_unstamp_outputs"}


def _imports(tree: ast.AST) -> list[tuple[str, str | None]]:
    """Return (fully qualified import, enclosing function) for every import."""
    found = []

    def visit(node: ast.AST, function: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            scope = child.name if isinstance(child, ast.FunctionDef) else function
            if isinstance(child, ast.Import):
                found.extend((alias.name, scope) for alias in child.names)
            elif isinstance(child, ast.ImportFrom) and child.module:
                found.extend((f"{child.module}.{alias.name}", scope) for alias in child.names)
            visit(child, scope)

    visit(tree, None)
    return found


@pytest.mark.parametrize("name", TRIAL_MODULES)
def test_trial_modules_import_no_fleet_transport_or_upload_code(name: str) -> None:
    tree = ast.parse((PACKAGE / name).read_text())
    for module, function in _imports(tree):
        assert not module.startswith(FORBIDDEN), (name, module)
        if module.startswith(IDENTITY):
            assert name == "executor.py" and function in IDENTITY_HOOKS, (name, module, function)


def test_every_trial_module_is_covered() -> None:
    assert {"local.py", "executor.py", "contract.py", "pids.py", "profile.py", "scratch.py"} <= set(
        TRIAL_MODULES
    )


def test_local_backend_replaces_every_identity_hook(tmp_path: Path) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    executor = backend(tmp_path, engine).executor
    assert executor._owner() is None
    assert executor._tenant() is None
    assert executor._stamp([], None) is None
    assert executor._unstamp([]) is None


# --- Bagelistan Review and fleet P2s/P3s on #362 ----------------------------------------------


class Running(FakeEngine):
    """The driver starts and never exits on its own."""


def _fleet_executor(tmp_path: Path, engine: FakeEngine) -> object:
    """A fleet executor on the same daemon, with its own scratch mount."""
    import dataclasses

    from bagel_mcp.sink.publish.trials.executor import Executor

    (tmp_path / "fleet-scratch").mkdir(exist_ok=True)
    profile = dataclasses.replace(
        TrialProfile.from_config(trials_config(tmp_path)),
        scratch_mount=str(tmp_path / "fleet-scratch"),
        scratch_host_path=str(tmp_path / "fleet-scratch"),
    )
    fleet = Executor(
        tmp_path / "fleet",
        profile,
        engine,
        tenant=lambda: TENANT,
        owner=lambda: None,
        stamp=lambda paths, owner: None,
        chown=lambda *a: None,
        verify_scratch=lambda *a, **k: None,
    )
    fleet.recover()
    return fleet


def test_local_recovery_never_touches_the_fleet_executors_trial(
    tmp_path: Path, no_network: None
) -> None:
    """P2: a second executor on one daemon must not sweep the other's resources."""
    from test.sink.publish.trials import test_trial_executor as fleet_tests

    engine = Running(SCHEMA_TEXT)
    engine.cgroup_root = tmp_path / "cgroup"
    (tmp_path / "capture").mkdir(exist_ok=True)
    (tmp_path / "capture" / "journal.json").write_text('{"sequence": 0}')
    fleet = _fleet_executor(tmp_path, engine)
    fleet.submit(fleet_tests.obligation(engine, fleet.profile), "exe_" + "f" * 32)
    for _ in range(6):
        if fleet.attempt("exe_" + "f" * 32)["phase"] == "running":
            break
        fleet.tick()
    assert fleet.attempt("exe_" + "f" * 32)["phase"] == "running"
    fleet_resources = (set(engine.containers), set(engine.networks))
    engine.run(
        [
            "network",
            "create",
            "--subnet",
            "10.9.9.0/28",
            "--label",
            "bagel.trial.execution=legacy",
            "legacy",
        ]
    )  # unlabelled: a pre-label orphan
    local_backend = backend(tmp_path, engine)  # recovers here
    assert fleet_resources[0] <= set(engine.containers)  # the fleet trial is untouched
    assert fleet_resources[1] <= set(engine.networks)
    assert "legacy" in engine.networks  # LocalBackend never sweeps unlabelled resources
    assert local_backend.executor.state["recovery_blocked"] is False
    fleet.recover()  # the fleet executor owns unlabelled legacy resources
    assert "legacy" not in engine.networks


def test_refuses_a_scratch_mount_claimed_by_a_fleet_executor(tmp_path: Path) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / local.SCRATCH_OWNER_FILE).write_text(
        '{"mode": "fleet", "root": "/var/lib/bagel/trials"}'
    )
    with pytest.raises(local.LocalRefusedError, match="used by the fleet trial worker"):
        backend(tmp_path, engine)


def test_refuses_a_host_with_an_enrolled_identity(tmp_path: Path) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    (tmp_path / "identity").mkdir()
    (tmp_path / "identity" / "identity.yaml").write_text("tenant: t\n")
    with pytest.raises(local.LocalRefusedError, match="enrolled fleet identity"):
        backend(tmp_path, engine, identity_directory=tmp_path / "identity")


def test_a_fleet_executor_claims_its_scratch_mount(tmp_path: Path) -> None:
    engine = FakeEngine(SCHEMA_TEXT)
    fleet = _fleet_executor(tmp_path, engine)
    marker = Path(fleet.profile.scratch_mount) / local.SCRATCH_OWNER_FILE
    assert json.loads(marker.read_text())["mode"] == "fleet"


def test_run_has_a_hard_bound_with_the_engine_down(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2: run() returns timed_out instead of looping forever.

    Deterministic: run()'s clock advances only when its loop sleeps, so the soft
    timeout always falls after the driver started (and the engine went down).
    """
    import types

    from bagel_mcp.sink.publish.trials.engine import EngineError

    engine = Running(SCHEMA_TEXT)
    now = [0.0]

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(local, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    local_backend = backend(tmp_path, engine, sleep=fake_sleep)
    real_run = engine.run

    def down_after_start(args: list[str], *, timeout: float = 60, check: bool = True) -> bytes:
        out = real_run(args, timeout=timeout, check=check)
        if args[0] == "start" and args[1].endswith("-driver"):

            def broken(*a: object, **k: object) -> object:
                raise EngineError("Docker operation failed: daemon gone")

            monkeypatch.setattr(engine, "inspect", broken)
            monkeypatch.setattr(engine, "labelled", broken)
        return out

    monkeypatch.setattr(engine, "run", down_after_start)
    result = local_backend.run(trial(), timeout=10, hard_grace=5)
    assert now[0] <= 16  # bounded: soft 10 s, hard 15 s of run()'s clock
    assert result.status == "timed_out"
    assert result.exit_class is None
    record = json.loads(
        (tmp_path / "local" / "records" / f"{result.execution_id}.json").read_text()
    )
    assert record["provenance"]["execution_id"] == result.execution_id


def test_ctrl_c_never_leaves_a_sandbox_running(tmp_path: Path, no_network: None) -> None:
    """P2: an exception out of run() preempts the attempt (try/finally)."""
    engine = Running(SCHEMA_TEXT)
    calls = []

    def interrupt_once_started(seconds: float) -> None:
        calls.append(seconds)
        if any(a[0] == "start" for a in engine.calls):
            raise KeyboardInterrupt

    local_backend = backend(tmp_path, engine, sleep=interrupt_once_started)
    with pytest.raises(KeyboardInterrupt):
        local_backend.run(trial())
    assert not [n for n in engine.containers if n.endswith(("-sut", "-driver"))]
    assert not engine.networks


def test_run_cancels_once_after_the_deadline(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = Running(SCHEMA_TEXT)
    local_backend = backend(tmp_path, engine)
    calls = []
    real_cancel = local_backend.executor.cancel

    def counted(*args: object, **kwargs: object) -> None:
        calls.append(args)
        real_cancel(*args, **kwargs)

    monkeypatch.setattr(local_backend.executor, "cancel", counted)
    result = local_backend.run(trial(), timeout=0.0, hard_grace=30)
    assert result.status == "cancelled"
    assert len(calls) == 1


def test_recovered_attempts_are_finished_before_a_new_trial(
    tmp_path: Path, no_network: None
) -> None:
    """Codex P2: reopening a state directory after a crash must not wedge it."""
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    first = backend(tmp_path, engine)
    stale = "exe_" + "a" * 32
    first.executor.submit(first.obligation(trial()), stale)
    for _ in range(6):
        first.executor.tick()
    reopened = backend(tmp_path, engine)  # the process died; same state directory
    assert reopened.executor.in_flight()
    result = reopened.run(trial())
    assert result.status == "executed"
    assert reopened.executor.attempt(stale)["phase"] in ("interrupted", "cancelled", "executed")


def test_the_schema_pull_uses_the_registry_policy_and_platform(
    tmp_path: Path, no_network: None
) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    local_backend = backend(tmp_path, engine)
    local_backend.obligation(trial())
    pull = next(a for a in engine.calls if a[0] == "pull")
    assert "--platform" in pull
    with pytest.raises(ValueError, match="approved driver registry"):
        local_backend.obligation(trial(driver_image="evil.example.com/x@sha256:" + "1" * 64))


class Raising:
    name = "broken"

    def score(self, artifacts: Path, manifest: dict) -> dict[str, float]:
        raise RuntimeError("scorer bug")


class NotADict:
    name = "weird"

    def score(self, artifacts: Path, manifest: dict) -> object:
        return [1, 2]


class Floats:
    name = "floats"

    def score(self, artifacts: Path, manifest: dict) -> dict[str, float]:
        return {"a": 0.0, "b": 1.0, "c": 1e-8}


class Vandal:
    name = "vandal"
    seen: Path | None = None

    def score(self, artifacts: Path, manifest: dict) -> dict[str, float]:
        Vandal.seen = artifacts
        for path in artifacts.iterdir():
            path.chmod(0o600)
            path.write_text("tampered")
        for entry in manifest["files"]:  # nested journaled data
            entry["sha256"] = "0" * 64
        manifest["runtimes"]["sut"]["name"] = "runc"
        return {"ok": 1}


@pytest.mark.parametrize("scorer", [Raising(), NotADict()])
def test_a_failing_scorer_keeps_the_provenance_record(
    tmp_path: Path, no_network: None, scorer: object
) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    result = backend(tmp_path, engine, scorer=scorer).run(trial())
    assert result.status == "executed"
    assert "error" in result.scores and result.scores["score_of_record"] is False
    record = json.loads(
        (tmp_path / "local" / "records" / f"{result.execution_id}.json").read_text()
    )
    assert record["provenance"] == result.provenance and "error" in record["scores"]


def test_finite_float_scores_are_accepted(tmp_path: Path, no_network: None) -> None:
    """Codex P2: 0.0, 1.0 and 1e-8 are finite numbers."""
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    result = backend(tmp_path, engine, scorer=Floats()).run(trial())
    assert result.scores["values"] == {"a": 0.0, "b": 1.0, "c": 1e-8}


def test_the_scorer_gets_a_private_copy(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    local_backend = backend(tmp_path, engine, scorer=Vandal())
    result = local_backend.run(trial())
    assert Vandal.seen != result.artifacts
    assert (result.artifacts / "result.json").read_text() == '{"pick_success": 1}'
    journaled = local_backend.executor.attempt(result.execution_id)["result"]
    assert all(f["sha256"] != "0" * 64 for f in journaled["files"])  # deep copy
    assert journaled["runtimes"]["sut"]["name"] == "runsc"
    assert result.provenance["runtimes"]["sut"] == "runsc"


def test_a_fleet_bound_obligation_is_refused_locally(tmp_path: Path, no_network: None) -> None:
    """Beyond the zero digest: a real tenant-bound approval digest is not local-dev."""
    from bagel_mcp.sink.publish.trials import contract

    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    local_backend = backend(tmp_path, engine)
    value = local_backend.obligation(trial())
    value["approval_digest"] = "sha256:" + "0" * 64
    value["approval_digest"] = contract.approval_digest(value, TENANT)
    with pytest.raises(ValueError, match="only local-dev"):
        local_backend.executor.submit(value, "exe_" + "3" * 32)


def test_local_installation_is_a_fixed_marker() -> None:
    assert local.LOCAL_INSTALLATION == "ins_" + local.contract.digest("bagel-local-dev")[:32]


def _resource(engine: FakeEngine, name: str, owner: str | None) -> None:
    """A labelled trial network, as an executor would create it."""
    labels = ["--label", "bagel.trial.execution=x"]
    if owner is not None:
        labels += ["--label", f"bagel.trial.owner={owner}"]
    engine.run(["network", "create", "--subnet", "10.9.8.0/28", *labels, name])


def test_the_fleet_recovery_spares_local_resources(tmp_path: Path, no_network: None) -> None:
    """Item 6: the reverse direction; the fleet never sweeps LocalBackend's resources."""
    engine = FakeEngine(SCHEMA_TEXT)
    local_backend = backend(tmp_path, engine)
    _resource(engine, "local-net", local_backend.executor.namespace)
    _resource(engine, "legacy-net", None)
    fleet = _fleet_executor(tmp_path, engine)  # recovers
    assert "local-net" in engine.networks
    assert "legacy-net" not in engine.networks  # the fleet owns pre-label orphans
    assert fleet.state["recovery_blocked"] is False


def test_fleet_ownership_fails_closed_when_inspect_fails(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet P3: an inspect returning nothing must not make a local resource legacy."""
    engine = FakeEngine(SCHEMA_TEXT)
    local_backend = backend(tmp_path, engine)
    _resource(engine, "local-net", local_backend.executor.namespace)
    monkeypatch.setattr(engine, "inspect", lambda kind, name: None)
    _fleet_executor(tmp_path, engine)
    assert "local-net" in engine.networks


def test_a_moved_fleet_state_root_still_sweeps_its_own(tmp_path: Path, no_network: None) -> None:
    """Fleet P3: the fleet namespace is constant, so a moved --state leaks nothing."""
    from bagel_mcp.sink.publish.trials.executor import Executor

    engine = FakeEngine(SCHEMA_TEXT)
    first = _fleet_executor(tmp_path, engine)
    _resource(engine, "fleet-net", first.namespace)
    moved = Executor(
        tmp_path / "moved-state",
        first.profile,
        engine,
        tenant=lambda: TENANT,
        verify_scratch=lambda *a, **k: None,
    )
    assert moved.namespace == first.namespace == "fleet"
    moved.recover()
    assert "fleet-net" not in engine.networks


def test_ctrl_c_while_finishing_a_recovered_attempt_preempts_it(
    tmp_path: Path, no_network: None
) -> None:
    """Fleet P3: finally preempts whatever is in flight, not only the new trial."""
    engine = Running(SCHEMA_TEXT)
    first = backend(tmp_path, engine)
    stale = "exe_" + "a" * 32
    first.executor.submit(first.obligation(trial()), stale)
    for _ in range(6):
        first.executor.tick()

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    reopened = backend(tmp_path, engine, sleep=interrupt)
    assert reopened.executor.in_flight()
    with pytest.raises(KeyboardInterrupt):
        reopened.run(trial())
    assert reopened.executor.attempt(stale)["cancel"] == "cancelled"  # preempted


def test_the_cli_refuses_an_identity_given_with_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Item 7: a robot enrolled at a non-default path is refused via --identity."""
    import sys

    (tmp_path / "scratch").mkdir()
    (tmp_path / "enrolled").mkdir()
    (tmp_path / "enrolled" / "identity.yaml").write_text("tenant: t\n")
    config = tmp_path / "config.json"
    config.write_text(json.dumps(trials_config(tmp_path)))
    spec = tmp_path / "trial.json"
    spec.write_text(
        json.dumps(
            {
                "driver_image": DRIVER,
                "software_image": SOFTWARE,
                "params": {},
                "limits": LIMITS,
                "candidate_id": "c",
            }
        )
    )
    argv = [
        "local",
        "--config",
        str(config),
        "--trial",
        str(spec),
        "--state",
        str(tmp_path / "state"),
        "--identity",
        str(tmp_path / "enrolled"),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exit_info:
        local.main()
    assert exit_info.value.code == 2
    assert "enrolled fleet identity" in capsys.readouterr().err


@pytest.mark.parametrize("form", ["file", "directory"])
def test_identity_is_refused_as_the_workers_file_or_its_directory(
    tmp_path: Path, form: str
) -> None:
    """Round 3 must-fix: the fleet worker's --identity names identity.yaml itself."""
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    enrolled = tmp_path / "robot-identity"
    enrolled.mkdir()
    (enrolled / "identity.yaml").write_text("tenant: t\n")
    given = enrolled / "identity.yaml" if form == "file" else enrolled
    with pytest.raises(local.LocalRefusedError, match="enrolled fleet identity"):
        backend(tmp_path, engine, identity_directory=given)


def test_a_recovery_owed_with_an_empty_journal_is_finished_before_submit(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: Docker down at construction must not wedge an empty backend."""
    from bagel_mcp.sink.publish.trials.engine import EngineError

    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    real = engine.labelled

    def down(kind: str, label: str) -> list[str]:
        raise EngineError("Docker operation failed: container ls")

    monkeypatch.setattr(engine, "labelled", down)
    local_backend = backend(tmp_path, engine)  # recover() cannot reach the engine
    assert local_backend.executor.state["recovery_blocked"] is True
    assert not local_backend.executor.in_flight()
    monkeypatch.setattr(engine, "labelled", real)  # Docker is back
    result = local_backend.run(trial())
    assert result.status == "executed"


def test_an_unavailable_engine_fails_fast_with_a_clear_error(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fleet round 4 P3: no hour-long wait, and no misleading "recovered trial" message."""
    import time

    from bagel_mcp.sink.publish.trials.engine import EngineError

    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")

    def down(kind: str, label: str) -> list[str]:
        raise EngineError("Docker operation failed: container ls")

    monkeypatch.setattr(engine, "labelled", down)  # down at construction and after
    monkeypatch.setattr(local, "OWED_SWEEP_SECONDS", 0.2)
    local_backend = backend(tmp_path, engine)
    began = time.monotonic()
    with pytest.raises(EngineError, match="engine is unavailable"):
        local_backend.run(trial())  # default timeout: an hour plus grace
    assert time.monotonic() - began < 5


class Hanging(FakeEngine):
    """After the driver starts, every engine call hangs for its whole timeout."""

    hung = False

    def run(self, args: list[str], *, timeout: float = 20, check: bool = True) -> bytes:
        if self.hung:
            import time

            time.sleep(timeout)
            from bagel_mcp.sink.publish.trials.engine import EngineError

            raise EngineError("Docker operation timed out: " + args[0])
        out = super().run(args, timeout=timeout, check=check)
        if args[0] == "start" and args[1].endswith("-driver"):
            self.hung = True
        return out

    def inspect(self, kind: str, name: str, timeout: float = 20) -> dict | None:
        if self.hung:
            self.run([kind, "inspect", name], timeout=timeout)
        return super().inspect(kind, name, timeout)

    def labelled(self, kind: str, label: str) -> list[str]:
        if self.hung:  # like the real engine: a docker ls through run()
            self.run([kind, "ls", "--filter", "label=" + label])
        return super().labelled(kind, label)


def test_run_returns_within_its_hard_bound_with_a_hanging_engine(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: blocking engine calls are clamped to the remaining hard budget."""
    import time

    monkeypatch.setattr(local, "MIN_ENGINE_CALL_SECONDS", 0.05)
    engine = Hanging(SCHEMA_TEXT)
    local_backend = backend(tmp_path, engine)
    timeout, hard_grace = 0.5, 0.5
    began = time.monotonic()
    result = local_backend.run(trial(), timeout=timeout, hard_grace=hard_grace)
    elapsed = time.monotonic() - began
    assert result.status in ("timed_out", "cancelled", "interrupted")
    # The margin covers the executor's own bounded cgroup-attach wait (2 s), not engine calls.
    from bagel_mcp.sink.publish.trials import executor as executor_module

    attach = executor_module.CGROUP_ATTACH_SECONDS
    assert elapsed < timeout + hard_grace + attach + 1.0, elapsed
    assert local_backend._until is None  # unclamped outside run()


def test_clamped_engine_is_private(tmp_path: Path, no_network: None) -> None:
    """Round 6 P3: the caller's engine object is never modified."""
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch")
    before = set(vars(engine))
    local_backend = backend(tmp_path, engine)
    assert local_backend.engine is not engine
    assert "run" not in vars(engine) and "run_limited" not in vars(engine)
    assert type(engine) is AutoFinish
    assert set(vars(engine)) == before
    local_backend.run(trial())  # still drives the caller's engine state
    assert any(a[0] == "start" for a in engine.calls)


def test_the_clamp_is_cleared_even_if_preempt_raises(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 6 P3: a raising preempt() must not leave every later call clamped."""
    engine = Running(SCHEMA_TEXT)

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    local_backend = backend(tmp_path, engine, sleep=interrupt)

    def broken_preempt(reason: str = "preempted") -> None:
        raise RuntimeError("preempt failed")

    monkeypatch.setattr(local_backend.executor, "preempt", broken_preempt)
    with pytest.raises(RuntimeError):
        local_backend.run(trial())
    assert local_backend._until is None


def test_an_instance_level_run_on_the_callers_engine_is_still_clamped(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 7 P3: the clamp wins over a run() set on the caller's object."""
    import time

    engine = FakeEngine(SCHEMA_TEXT)
    local_backend = backend(tmp_path, engine)
    seen = []

    def recording(args: list[str], timeout: float = 20, check: bool = True) -> bytes:
        seen.append(timeout)
        return b""

    monkeypatch.setattr(engine, "run", recording)  # an instance attribute, shared __dict__
    local_backend._until = time.monotonic() + 0.2  # inside run(): hard bound active
    local_backend.engine.run(["version"], timeout=60)
    local_backend.engine.labelled("container", "x")  # base method: inner run clamped too
    local_backend._until = None
    assert seen and max(seen) <= local.MIN_ENGINE_CALL_SECONDS


def test_a_hard_timeout_is_recorded_in_the_provenance_record(
    tmp_path: Path, no_network: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: the record file stores timed_out, not an intermediate cleanup phase."""
    monkeypatch.setattr(local, "MIN_ENGINE_CALL_SECONDS", 0.05)
    engine = Hanging(SCHEMA_TEXT)
    local_backend = backend(tmp_path, engine)
    result = local_backend.run(trial(), timeout=0.3, hard_grace=0.3)
    record = json.loads(
        (tmp_path / "local" / "records" / f"{result.execution_id}.json").read_text()
    )
    assert result.status == "timed_out"
    assert result.provenance["status"] == "timed_out"
    assert record["provenance"]["status"] == "timed_out"


@pytest.mark.parametrize("name", ["run", "run_limited"])
def test_engine_timeout_is_keyword_only(name: str) -> None:
    """EXT-107: the clamp wrapper takes ``timeout`` by keyword; so must the engine."""
    import inspect

    from bagel_mcp.sink.publish.trials.engine import Engine

    parameter = inspect.signature(getattr(Engine, name)).parameters["timeout"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
