"""NavScorer and NavRunner against the real LocalBackend and a fake container engine."""

import hashlib
import json
from pathlib import Path

import pytest

from bagel_mcp.nav import runner as nav_runner
from bagel_mcp.nav import space as nav_space
from bagel_mcp.nav.scores import NavConfig
from bagel_mcp.nav.space import Candidate
from bagel_mcp.sink.publish.trials.local import LocalBackend
from bagel_mcp.sink.publish.trials.profile import TrialProfile
from test.sink.publish.trials.fake_engine import DRIVER, SOFTWARE, FakeEngine
from test.sink.publish.trials.test_trial_executor import CEILING, trials_config

FIXTURES = Path(__file__).parent / "fixtures"
RECORDING = FIXTURES / "run_01.mcap"
SCHEMA = json.dumps(
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["world", "route", "seed", "time_limit", "goal_tolerance"],
        "bagel": {"sut_port": 8080},
        "properties": {
            "max_vel_x": {"type": "number", "minimum": 0.1, "maximum": 1},
            "world": {"type": "string", "maxLength": 64},
            "route": {"type": "string", "maxLength": 256},
            "seed": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1},
            "time_limit": {"type": "number", "minimum": 1, "maximum": 3600},
            "goal_tolerance": {"type": "number", "minimum": 0.0001, "maximum": 10},
        },
    }
)
PARAMS = {"world": "w", "route": "0,0,0;1,0,0", "seed": 5, "time_limit": 60, "goal_tolerance": 0.25}
LIMITS = {
    **{k: v for k, v in CEILING.items() if k != "offline_grace_seconds"},
    "wall_seconds": 600,
    "output_total_bytes": 2**29,
}
BASELINE = "ab" * 32


class Driver(FakeEngine):
    """The driver writes what a nav driver writes and exits."""

    def __init__(self, scratch: Path, files: dict | None, exit_code: int = 0) -> None:
        super().__init__(SCHEMA)
        self.scratch, self.files, self.exit_code = scratch, files, exit_code

    def run(self, args: list[str], *, timeout: float = 60, check: bool = True) -> bytes:
        out = super().run(args, timeout=timeout, check=check)
        if args[0] == "start" and args[1].endswith("-driver"):
            execution = next(self.scratch.iterdir())
            for name, data in (self.files or {}).items():
                (execution / name).write_bytes(data)
            self.finish_driver(self.exit_code)
        return out


def good_files(baseline: str = BASELINE) -> dict:
    return {
        "recording.mcap": RECORDING.read_bytes(),
        "result.json": json.dumps({"state": "done", "baseline_sha256": baseline}).encode(),
    }


def make_runner(
    tmp_path: Path, engine: FakeEngine, config: dict | None = None, **kwargs: object
) -> nav_runner.NavRunner:
    (tmp_path / "scratch").mkdir(exist_ok=True)
    (tmp_path / "capture").mkdir(exist_ok=True)
    (tmp_path / "capture" / "journal.json").write_text('{"sequence": 0}')
    engine.cgroup_root = tmp_path / "cgroup"
    space = nav_space.parse(
        {
            "schema": "bagel.nav.space.v1",
            "params_file": "p.yaml",
            "knobs": {"max_vel_x": {"path": "a.b", "type": "float", "range": [0.2, 0.9]}},
        }
    )
    backend = LocalBackend(
        tmp_path / "local",
        TrialProfile.from_config(config or trials_config(tmp_path)),
        engine,
        scorer=nav_runner.NavScorer(NavConfig()),
        sleep=lambda seconds: None,
        chown=lambda *args: None,
        verify_scratch=lambda *args, **kw: None,
        identity_directory=tmp_path / "no-identity",
    )
    return nav_runner.NavRunner(
        backend, space, driver_image=DRIVER, software_image=SOFTWARE, limits=LIMITS, **kwargs
    )


def candidate(**knobs: float) -> Candidate:
    return Candidate("c0007", knobs)


def test_a_clean_trial_returns_flat_scores_and_the_recordings_identity(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", good_files())
    runner = make_runner(tmp_path, engine)
    result = runner.run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "ok"
    assert result.scores["goal_reached"] == 1.0
    assert result.scores["time_to_goal_s"] == pytest.approx(17.0, abs=0.2)
    assert "min_obstacle_distance_m" not in result.scores  # unavailable is absent, never 0
    assert result.score_status["min_obstacle_distance_m"] == "unavailable"
    assert result.recording_sha256 == hashlib.sha256(RECORDING.read_bytes()).hexdigest()
    assert result.baseline_sha256 == BASELINE
    assert result.recording.read_bytes() == RECORDING.read_bytes()
    record = json.loads(
        (tmp_path / "local" / "records" / f"{result.execution_id}.json").read_text()
    )
    assert record["provenance"]["run_id"] == result.run_id
    assert record["provenance"]["candidate_id"] == "c0007"
    assert record["scores"]["scorer"] == "nav"


def test_the_trial_carries_knobs_and_scenario_params_and_no_identity(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", good_files())
    make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    sent = [
        arg.split("=", 1)[1]
        for call in engine.calls
        for arg in call
        if arg.startswith("BAGEL_TRIAL_PARAMS=")
    ]
    assert [json.loads(value) for value in sent] == [{**PARAMS, "max_vel_x": 0.5}]
    assert "c0007" not in json.dumps(sent)


def test_a_candidate_outside_the_space_is_refused_before_any_container(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", good_files())
    runner = make_runner(tmp_path, engine)
    with pytest.raises(ValueError):
        runner.run(candidate(max_vel_x=0.95), PARAMS)
    assert not any(call[0] == "start" for call in engine.calls)


@pytest.mark.parametrize("exit_class", ["driver_error"])
def test_a_failing_driver_is_a_crash_of_the_candidate(tmp_path: Path, exit_class: str) -> None:
    engine = Driver(tmp_path / "scratch", good_files(), exit_code=1)
    result = make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "crashed"
    assert result.exit_class == exit_class
    assert result.scores == {}


def test_a_failing_driver_says_why_in_the_result(tmp_path: Path) -> None:
    said = {"state": "failed", "detail": "TrialError: the simulator failed: Nav2 never came up"}
    engine = Driver(tmp_path / "scratch", {"result.json": json.dumps(said).encode()}, exit_code=1)
    result = make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "crashed"
    assert "Nav2 never came up" in result.detail


def test_a_failing_driver_with_an_unreadable_result_still_crashes(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", {"result.json": b"\xff not json"}, exit_code=1)
    result = make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "crashed"


def test_the_simulator_runs_as_a_candidate_under_runsc_by_default(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", good_files())
    result = make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    record = json.loads(
        (tmp_path / "local" / "records" / f"{result.execution_id}.json").read_text()
    )
    assert record["provenance"]["runtimes"] == {"sut": "runsc", "driver": "runsc"}


def test_a_profile_that_opts_into_operator_software_runs_the_simulator_under_runc(
    tmp_path: Path,
) -> None:
    # Fallback F1: the sample's own simulator image runs as operator software.
    config = trials_config(
        tmp_path, runtimes={"sut": "runsc", "driver": "runsc", "operator_sut": "runc"}
    )
    profile = TrialProfile.from_config(config)
    assert nav_runner.runtime_class_for(profile) == "operator"
    engine = Driver(tmp_path / "scratch", good_files())
    runner = make_runner(tmp_path, engine, config, runtime_class="operator")
    result = runner.run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "ok"
    record = json.loads(
        (tmp_path / "local" / "records" / f"{result.execution_id}.json").read_text()
    )
    assert record["provenance"]["runtimes"] == {"sut": "runc", "driver": "runsc"}
    assert runner.describe()["runtime_class"] == "operator"


def test_without_the_opt_in_the_simulator_is_a_candidate(tmp_path: Path) -> None:
    assert nav_runner.runtime_class_for(TrialProfile.from_config(trials_config(tmp_path))) == (
        "candidate"
    )


def test_a_clean_run_with_no_recording_is_ok_with_no_scores(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", {"result.json": b"{}"})
    result = make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "ok"
    assert result.scores == {}
    assert "recording.mcap" in result.detail


def test_an_unreadable_recording_is_ok_with_no_scores(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", {"recording.mcap": b"not an mcap"})
    result = make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "ok"
    assert result.scores == {}
    assert result.detail


def test_engine_failures_are_infrastructure_not_the_candidates(tmp_path: Path) -> None:
    engine = Driver(tmp_path / "scratch", good_files())
    engine.runtimes = {"runc": {"path": "runc"}}  # runsc missing: an isolation refusal
    result = make_runner(tmp_path, engine).run(candidate(max_vel_x=0.5), PARAMS)
    assert result.kind == "infrastructure"
    assert "runsc" in result.detail


def test_describe_names_the_images_limits_and_scoring(tmp_path: Path) -> None:
    runner = make_runner(tmp_path, Driver(tmp_path / "scratch", good_files()))
    assert runner.describe() == {
        "driver_image": DRIVER,
        "software_image": SOFTWARE,
        "limits": LIMITS,
        "runtime_class": "candidate",
        "scoring": NavConfig().model_dump(mode="json"),
    }
