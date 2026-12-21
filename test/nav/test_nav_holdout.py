"""Held-out scenarios: private, committed to, budgeted, and reported only in aggregate."""

import json
import math
import random
import subprocess
from pathlib import Path

import pytest
import yaml

from bagel_mcp.nav import holdout
from bagel_mcp.nav import scenarios as nav_scenarios
from bagel_mcp.nav.space import Candidate
from bagel_mcp.nav.trial import TrialResult
from test.nav import fakes

DEV = nav_scenarios.parse(
    {
        "schema": "bagel.nav.scenarios.v1",
        "world": "w",
        "scenarios": [
            {
                "id": "door-run",
                "start": [-2.0, -0.5, 0.0],
                "goals": [[1.5, 0.5, 0.0]],
                "seed": 11,
                "time_limit": 120,
                "goal_tolerance": 0.25,
            }
        ],
    }
)
BASELINE = Candidate("c0000", {})
BEST = Candidate("c0007", {"speed": 8})


def formula(knobs: dict) -> float:
    return 100.0 - 5.0 * knobs.get("speed", 0)  # the baseline: 100; best: 60


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "store"
    monkeypatch.setenv(holdout.STORE_ENV, str(root))
    return root


def free_space() -> holdout.FreeSpace:
    return holdout.FreeSpace.from_bounds(-6, -6, 6, 6)


def new(count: int = 4, **kwargs: object) -> dict:
    return holdout.new_set("w", count, DEV, free_space(), **kwargs)


def test_a_new_set_has_opaque_ids_a_commitment_and_a_private_directory(store: Path) -> None:
    commitment = new()
    assert set(commitment) == {"set", "scenarios_sha256", "scenarios"}
    assert commitment["scenarios"] == 4
    directory = store / commitment["set"]
    assert (directory.stat().st_mode & 0o777) == 0o700
    body = yaml.safe_load((directory / "scenarios.yaml").read_text())
    assert [s["id"] for s in body["scenarios"]] == ["ho-01", "ho-02", "ho-03", "ho-04"]
    assert body["world"] == "w"
    parsed = nav_scenarios.parse(body)
    assert all(s.time_limit == 120 and s.goal_tolerance == 0.25 for s in parsed.scenarios)


def test_the_routes_are_private_each_time_and_far_from_the_dev_routes(store: Path) -> None:
    first, second = new(), new()
    assert first["scenarios_sha256"] != second["scenarios_sha256"]  # os.urandom, not a seed
    for name in (first["set"], second["set"]):
        loaded = nav_scenarios.load(store / name / "scenarios.yaml")
        dev_points = [DEV.scenarios[0].start, *DEV.scenarios[0].goals]
        for scenario in loaded.scenarios:
            for point in (scenario.start, *scenario.goals):
                assert all(math.dist(point[:2], d[:2]) >= 1.0 for d in dev_points)
            assert math.dist(scenario.start[:2], scenario.goals[0][:2]) >= 2.0


def test_sampling_stays_in_the_free_cells_of_a_map(store: Path, tmp_path: Path) -> None:
    # 20 x 20 cells at 0.5 m: a wall across the middle, so only the top half is free.
    pixels = bytearray([254] * 400)
    for row in range(10, 20):
        pixels[row * 20 : row * 20 + 20] = bytes([0] * 20)
    (tmp_path / "m.pgm").write_bytes(b"P5\n20 20\n255\n" + bytes(pixels))
    (tmp_path / "m.yaml").write_text(
        "image: m.pgm\nresolution: 0.5\norigin: [0.0, 0.0, 0.0]\nnegate: 0\n"
        "occupied_thresh: 0.65\nfree_thresh: 0.25\n"
    )
    free = holdout.FreeSpace.from_map(tmp_path / "m.yaml", clearance=0.0)
    dev = nav_scenarios.parse(
        {
            **yaml.safe_load("schema: bagel.nav.scenarios.v1\nworld: w"),
            "scenarios": [
                {
                    "id": "d",
                    "start": [9, 9, 0],
                    "goals": [[9, 8, 0]],
                    "seed": 1,
                    "time_limit": 50,
                    "goal_tolerance": 0.2,
                }
            ],
        }
    )
    commitment = holdout.new_set("w", 3, dev, free, rng_seed=1)
    loaded = nav_scenarios.load(store / commitment["set"] / "scenarios.yaml")
    for scenario in loaded.scenarios:
        for x, y, _ in (scenario.start, *scenario.goals):
            assert 0 <= x <= 10 and 5 <= y <= 10  # rows 0-9 are y 5..10 in map coordinates


def test_a_pgm_header_may_carry_comments(tmp_path: Path) -> None:
    pixels = bytes([254] * 16)
    (tmp_path / "m.pgm").write_bytes(b"P5\n# CREATOR: map_saver 0.1\n4 4 # size\n255\n" + pixels)
    (tmp_path / "m.yaml").write_text(
        "image: m.pgm\nresolution: 1.0\norigin: [0.0, 0.0, 0.0]\nnegate: 0\nfree_thresh: 0.25\n"
    )
    free = holdout.FreeSpace.from_map(tmp_path / "m.yaml", clearance=0.0)
    x, y, _ = free.sample(__import__("random").Random(1))
    assert 0 <= x <= 4 and 0 <= y <= 4


def test_too_small_a_world_is_refused(store: Path) -> None:
    with pytest.raises(ValueError, match="place"):
        holdout.new_set("w", 2, DEV, holdout.FreeSpace.from_bounds(-0.5, -0.5, 0.5, 0.5))


def test_the_store_may_not_live_in_a_git_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)  # noqa: S603, S607
    monkeypatch.setenv(holdout.STORE_ENV, str(repo / "holdout"))
    with pytest.raises(ValueError, match="git"):
        new()


def test_default_store_is_under_the_home_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(holdout.STORE_ENV, raising=False)
    assert holdout.store_root() == Path.home() / ".bagel-eval" / "nav-holdout"


def test_a_changed_set_is_refused_against_its_commitment(store: Path) -> None:
    commitment = new()
    holdout.Holdout(commitment)  # opens
    path = store / commitment["set"] / "scenarios.yaml"
    path.write_text(path.read_text() + "\n# edited\n")
    with pytest.raises(holdout.CommitmentError):
        holdout.Holdout(commitment)
    with pytest.raises(holdout.CommitmentError):
        holdout.Holdout({**commitment, "set": "hs_missing"})


def run(store_commitment: dict, study: str, runner: fakes.FormulaRunner, **kwargs: object) -> dict:
    roots: list[Path] = []

    def make_runner(root: Path) -> fakes.FormulaRunner:
        roots.append(root)
        return runner

    kwargs.setdefault("repeats", 2)
    kwargs.setdefault("min_gain", 0.05)
    result = holdout.Holdout(store_commitment).evaluate(
        study, BASELINE, BEST, fakes.objective(), make_runner, **kwargs
    )
    result["_roots"] = roots
    return result


def test_the_result_is_quantized_aggregate_only(store: Path) -> None:
    commitment = new()
    result = run(commitment, "st_a", fakes.FormulaRunner(formula, noise=1.0))
    roots = result.pop("_roots")
    assert set(result) == {
        "objective_baseline",
        "objective_best",
        "baseline_status",
        "best_status",
        "improved",
        "scenarios",
        "repeats",
    }
    assert result["improved"] is True
    assert result["scenarios"] == 4 and result["repeats"] == 2
    for key in ("objective_baseline", "objective_best"):
        assert result[key] == round(round(result[key] / 0.05) * 0.05, 2)
    assert result["objective_baseline"] > result["objective_best"]
    assert roots == [store / commitment["set"] / "runs" / "st_a"]  # not the study directory


def test_the_runner_sees_params_not_scenario_ids(store: Path) -> None:
    commitment = new()
    runner = fakes.FormulaRunner(formula)
    run(commitment, "st_a", runner)
    assert len(runner.calls) == 2 * 4 * 2  # baseline and best, 4 scenarios, 2 repeats
    for _, params in runner.calls:
        assert "ho-" not in json.dumps(params)
        assert set(params) == {"world", "route", "seed", "time_limit", "goal_tolerance"}
    seeds = {(c, p["route"]): set() for c, p in runner.calls}
    for candidate, params in runner.calls:
        seeds[(candidate, params["route"])].add(params["seed"])
    assert all(len(s) == 2 for s in seeds.values())  # a new seed for each repeat


def test_an_improvement_inside_the_noise_is_not_reliable(store: Path) -> None:
    commitment = new()
    # A 5% gain on a baseline that moves far more than that between repeats.
    result = run(
        commitment, "st_a", fakes.FormulaRunner(lambda k: 100 - k.get("speed", 0), noise=400)
    )
    assert result["improved"] is False


def test_a_gain_below_min_gain_is_not_an_improvement(store: Path) -> None:
    commitment = new()
    runner = fakes.FormulaRunner(lambda k: 100.0 - 0.1 * k.get("speed", 0))
    assert run(commitment, "st_a", runner)["improved"] is False


def test_three_comparisons_per_set_across_studies(store: Path) -> None:
    commitment = new()
    for study in ("st_1", "st_2", "st_3"):
        run(commitment, study, fakes.FormulaRunner(formula))
    with pytest.raises(holdout.SpentError, match="holdout new"):
        run(commitment, "st_4", fakes.FormulaRunner(formula))
    lines = (store / commitment["set"] / "evaluations.jsonl").read_text().splitlines()
    assert {json.loads(line)["study"] for line in lines} == {"st_1", "st_2", "st_3"}


def test_a_study_that_already_compared_gets_the_same_answer_for_free(store: Path) -> None:
    commitment = new()
    first = run(commitment, "st_1", fakes.FormulaRunner(formula, noise=1.0))
    runner = fakes.FormulaRunner(formula)
    again = run(commitment, "st_1", runner)
    assert {k: v for k, v in again.items() if k != "_roots"} == {
        k: v for k, v in first.items() if k != "_roots"
    }
    assert runner.calls == []


def test_an_infrastructure_failure_stops_without_spending_a_second_comparison(store: Path) -> None:
    commitment = new()
    down = fakes.FormulaRunner(
        formula, outcome=lambda i, c, p: TrialResult("infrastructure", detail="engine down")
    )
    with pytest.raises(holdout.InfrastructureError, match="engine down"):
        run(commitment, "st_1", down)
    assert len(down.calls) == 2  # tried, then retried once
    run(commitment, "st_1", fakes.FormulaRunner(formula))  # the same study finishes it
    for study in ("st_2", "st_3"):
        run(commitment, study, fakes.FormulaRunner(formula))
    with pytest.raises(holdout.SpentError):
        run(commitment, "st_4", fakes.FormulaRunner(formula))


def test_a_crashing_candidate_is_judged_not_retried(store: Path) -> None:
    commitment = new()
    crash = fakes.FormulaRunner(
        formula,
        outcome=lambda i, c, p: TrialResult("crashed", exit_class="sut_exited")
        if c.candidate_id == "c0007"
        else None,
    )
    result = run(commitment, "st_1", crash)
    assert result["improved"] is False
    assert result["objective_best"] is None


def test_only_this_module_names_the_store_variable() -> None:
    package = Path(holdout.__file__).parent
    for path in package.glob("*.py"):
        mentions = holdout.STORE_ENV in path.read_text(encoding="utf-8")
        assert mentions == (path.name == "holdout.py"), path.name


def test_an_unscored_baseline_is_never_beaten(store: Path) -> None:
    commitment = new()
    broken = fakes.FormulaRunner(
        formula,
        outcome=lambda i, c, p: TrialResult("crashed", exit_class="sut_exited")
        if c.candidate_id == "c0000"
        else None,
    )
    result = run(commitment, "st_1", broken)
    assert result["improved"] is False  # nothing to measure the gain against
    assert result["objective_baseline"] is None


def test_a_scored_baseline_that_breaks_a_requirement_is_beaten_by_a_feasible_candidate(
    store: Path,
) -> None:
    commitment = new()

    def short(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.candidate_id == "c0000":
            return TrialResult(
                "ok",
                scores={"time_to_goal_s": 50.0, "goals_reached_fraction": 0.0},
                exit_class="ok",
            )
        return None

    assert run(commitment, "st_1", fakes.FormulaRunner(formula, outcome=short))["improved"] is True


def _misses_its_goal(label: str) -> object:
    """Outcome: ``label`` finishes every trial without reaching a goal (no time to goal)."""

    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.candidate_id == label:
            return TrialResult("ok", scores={"goals_reached_fraction": 0.0}, exit_class="ok")
        return None

    return outcome


def test_a_baseline_with_no_value_because_it_misses_its_goal_is_beaten(store: Path) -> None:
    # The goal was not reached, so there is no time to goal and no objective value, but the
    # miss is a recorded violation of a requirement: a feasible, scored candidate beats it.
    result = run(new(), "st_1", fakes.FormulaRunner(formula, outcome=_misses_its_goal("c0000")))
    assert result["improved"] is True
    assert result["objective_baseline"] is None
    assert result["baseline_status"] == "missed a requirement"
    assert result["best_status"] == "met every requirement"


def test_a_baseline_that_missed_a_goal_is_not_beaten_by_a_candidate_that_did_too(
    store: Path,
) -> None:
    both = lambda i, c, p: TrialResult(  # noqa: E731
        "ok", scores={"goals_reached_fraction": 0.0}, exit_class="ok"
    )
    result = run(new(), "st_1", fakes.FormulaRunner(formula, outcome=both))
    assert result["improved"] is False
    assert result["best_status"] == "missed a requirement"


def test_a_candidate_that_crashes_does_not_beat_a_baseline_that_missed_its_goal(
    store: Path,
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.candidate_id == "c0000":
            return TrialResult("ok", scores={"goals_reached_fraction": 0.0}, exit_class="ok")
        return TrialResult("crashed", exit_class="sut_exited")

    result = run(new(), "st_1", fakes.FormulaRunner(formula, outcome=outcome))
    assert result["improved"] is False
    assert result["best_status"] == "could not be scored"


def test_a_candidate_that_is_infeasible_on_some_held_out_trial_does_not_beat_a_failing_baseline(
    store: Path,
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.candidate_id == "c0000":
            return TrialResult("ok", scores={"goals_reached_fraction": 0.0}, exit_class="ok")
        if i % 5 == 3:  # one candidate trial misses its goal
            return TrialResult("ok", scores={"goals_reached_fraction": 0.0}, exit_class="ok")
        return None

    result = run(new(), "st_1", fakes.FormulaRunner(formula, outcome=outcome))
    assert result["improved"] is False


def test_a_baseline_with_one_crashed_trial_stays_unbeatable_even_if_others_missed(
    store: Path,
) -> None:
    # A crash is flakiness, not a recorded violation: mixing it with a goal miss does not
    # make the baseline beatable.
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.candidate_id != "c0000":
            return None
        if i == 0:
            return TrialResult("crashed", exit_class="sut_exited")
        return TrialResult("ok", scores={"goals_reached_fraction": 0.0}, exit_class="ok")

    result = run(new(), "st_1", fakes.FormulaRunner(formula, outcome=outcome))
    assert result["improved"] is False
    assert result["baseline_status"] == "could not be scored"


def test_a_baseline_with_a_missing_score_and_no_violation_is_still_never_beaten(
    store: Path,
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.candidate_id == "c0000":  # reached, but the time score is absent
            return TrialResult("ok", scores={"goals_reached_fraction": 1.0}, exit_class="ok")
        return None

    result = run(new(), "st_1", fakes.FormulaRunner(formula, outcome=outcome))
    assert result["improved"] is False
    assert result["baseline_status"] == "could not be scored"


def test_a_torn_log_line_is_dropped_so_the_set_stays_usable(store: Path) -> None:
    commitment = new()
    run(commitment, "st_1", fakes.FormulaRunner(formula))
    log = store / commitment["set"] / "evaluations.jsonl"
    log.write_text(log.read_text() + '{"study": "st_2", "sta')
    again = run(commitment, "st_2", fakes.FormulaRunner(formula))  # opens, repairs, continues
    assert again["improved"] is True
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    assert {x["study"] for x in lines} == {"st_1", "st_2"}


def test_a_rotated_map_origin_rotates_the_sampled_poses(tmp_path: Path) -> None:
    # 10 x 10 cells at 1 m, all free, origin (100, 200) with a 90 degree yaw: map-local
    # (u, v) in 0..10 lands at world (100 - v, 200 + u).
    (tmp_path / "m.pgm").write_bytes(b"P5\n10 10\n255\n" + bytes([254] * 100))
    (tmp_path / "m.yaml").write_text(
        f"image: m.pgm\nresolution: 1.0\norigin: [100.0, 200.0, {math.pi / 2}]\nnegate: 0\n"
    )
    free = holdout.FreeSpace.from_map(tmp_path / "m.yaml", clearance=0.0)
    rng = random.Random(3)  # noqa: S311 -- a test seed, not a secret
    for _ in range(50):
        x, y, _ = free.sample(rng)
        assert 90 <= x <= 100 and 200 <= y <= 210
