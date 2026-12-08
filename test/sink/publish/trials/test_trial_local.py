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
from test.sink.publish.trials.test_trial_executor import CEILING, SCHEMA_TEXT, trials_config

LIMITS = {**{k: v for k, v in CEILING.items() if k != "offline_grace_seconds"}, "wall_seconds": 600}
PACKAGE = Path(local.__file__).parent


class AutoFinish(FakeEngine):
    """The driver writes one output and exits as soon as it starts."""

    def __init__(self, schema: str, scratch: Path, exit_code: int = 0) -> None:
        super().__init__(schema)
        self.scratch = scratch
        self.exit_code = exit_code

    def run(self, args: list[str], timeout: float = 60, check: bool = True) -> bytes:
        out = super().run(args, timeout, check)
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
    engine.cgroup_root = tmp_path / "cgroup"
    return LocalBackend(
        tmp_path / "local",
        TrialProfile.from_config(trials_config(tmp_path)),
        engine,
        sleep=lambda seconds: None,
        chown=lambda *args: None,
        verify_scratch=lambda *args, **kwargs: None,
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


def test_failed_trial_score_is_never_of_record(tmp_path: Path, no_network: None) -> None:
    engine = AutoFinish(SCHEMA_TEXT, tmp_path / "scratch", exit_code=3)
    result = backend(tmp_path, engine, scorer=SuccessScorer()).run(trial())
    assert result.exit_class == "driver_error"
    assert result.scores is not None  # executed, scored for the developer, never of record
    assert result.scores["score_of_record"] is False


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


def test_trial_path_imports_no_fleet_transport_identity_or_upload_code() -> None:
    forbidden = (
        "httpx",
        "bagel_mcp.sink.publish.delivery.main",
        "bagel_mcp.sink.publish.uploads",
        "bagel_mcp.sink.publish.identity",
        "bagel_mcp.sink.publish.applications",
        "bagel_mcp.sink.publish.pairing",
        "bagel_mcp.sink.publish.mqtt",
    )
    for name in (
        "local.py",
        "executor.py",
        "isolation.py",
        "collect.py",
        "engine.py",
        "journal.py",
    ):
        tree = ast.parse((PACKAGE / name).read_text())
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
        assert not [m for m in modules if m.startswith(forbidden)], (name, modules)
