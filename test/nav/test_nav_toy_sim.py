"""The toy simulator: reproducible runs, the committed scores, a known best lookahead."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from bagel_mcp.nav import scores as nav_scores
from test.nav import toy

EXPECTED = json.loads((Path(__file__).parent / "fixtures" / "toy_expected.json").read_text())
GRID = (0.2, 0.6, 1.0, 1.4, 1.8, 2.2)
KNOBS = {"baseline": {}, "lookahead_0.6": {"lookahead": 0.6}}


def test_two_runs_write_the_same_bytes(tmp_path: Path) -> None:
    first = toy.run(tmp_path / "a", {"lookahead": 0.6})
    second = toy.run(tmp_path / "b", {"lookahead": 0.6})
    assert first.read_bytes() == second.read_bytes()


def test_a_new_seed_changes_the_run(tmp_path: Path) -> None:
    first = toy.run(tmp_path / "a", seed=100)
    second = toy.run(tmp_path / "b", seed=101)
    assert first.read_bytes() != second.read_bytes()


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_scores_match_the_committed_expected_scores(name: str, tmp_path: Path) -> None:
    """The same numbers on every architecture, up to the maths library's last digits."""
    got = toy.flat_scores(toy.run(tmp_path, KNOBS[name]))
    for score, want in EXPECTED[name].items():
        assert got[score] == pytest.approx(want, rel=0.02, abs=0.01), score


def test_the_recording_carries_every_topic_the_scores_read(tmp_path: Path) -> None:
    report = nav_scores.score(toy.run(tmp_path), nav_scores.NavConfig())
    assert report["source"]["clock"] == "sim"
    statuses = {name: entry["status"] for name, entry in report["scores"].items()}
    for name in (
        "goal_reached", "goals_reached_fraction", "time_to_goal_s", "path_dev_p95_m",
        "loc_jump_count", "loc_error_rmse_m", "loc_error_max_m", "freeze_count",
    ):  # fmt: skip
        assert statuses[name] == "ok", name


def test_the_known_best_lookahead_is_in_the_grid_interior(tmp_path: Path) -> None:
    """Short lookahead wobbles and crawls; long cuts the path: the best is in between."""
    objective = toy.objective()
    values = {}
    for seed in (100, 101, 102):
        for lookahead in GRID:
            evaluation = objective.evaluate(
                toy.flat_scores(toy.run(tmp_path / f"{seed}-{lookahead}", {"lookahead": lookahead},
                                        seed=seed))
            )  # fmt: skip
            values[seed, lookahead] = evaluation.value if evaluation.feasible else float("inf")
        best = min(GRID, key=lambda la: values[seed, la])
        assert best == 0.6, (seed, {la: values[seed, la] for la in GRID})
        others = sorted(values[seed, la] for la in GRID if la != 0.6)
        assert values[seed, 0.6] < 0.95 * others[0]


def test_correction_gain_trades_drift_against_jumps(tmp_path: Path) -> None:
    none = toy.flat_scores(toy.run(tmp_path / "none", {"correction_gain": 0.0}, odom_drift=0.1))
    some = toy.flat_scores(toy.run(tmp_path / "some", {"correction_gain": 0.4}, odom_drift=0.1))
    assert none["loc_error_max_m"] > 3 * some["loc_error_max_m"]


def test_a_route_that_cannot_finish_is_canceled_at_the_time_limit(tmp_path: Path) -> None:
    got = toy.flat_scores(toy.run(tmp_path, time_limit=5))
    assert got["goals_reached_fraction"] == 0.0
    assert "time_to_goal_s" not in got  # absent, never a large number


@pytest.mark.parametrize("route", ["", "0,0,0", "0,0,0;x,1,0", "0,0;1,1", "0,0,0;0,0,0"])
def test_a_bad_route_exits_one_with_a_reason(route: str, tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(toy.TOY / "toy_sim.py"), "--params", str(toy.TOY / "baseline.yaml"),
         "--route", route, "--seed", "1", "--time-limit", "10", "--goal-tolerance", "0.25",
         "--out", str(tmp_path / "r.mcap")],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 1
    assert "RouteError" in done.stderr


def test_the_command_line_prints_one_json_summary(tmp_path: Path) -> None:
    params = toy.scenario_params()
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(toy.TOY / "toy_sim.py"), "--params", str(toy.TOY / "baseline.yaml"),
         "--world", "toy", "--route", params["route"], "--seed", "100", "--time-limit", "120",
         "--goal-tolerance", "0.25", "--odom-drift", "0.03", "--out", str(tmp_path / "r.mcap")],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    summary = json.loads(done.stdout.splitlines()[-1])
    assert summary["goals"] == 2
    assert summary["sim_seconds"] > 0


def test_a_route_that_returns_to_its_start_runs(tmp_path: Path) -> None:
    got = toy.flat_scores(toy.run(tmp_path, route="0,0,0;3,0,0;0,0,3.14"))
    assert got["goals_reached_fraction"] == 1.0


def test_a_zero_length_leg_between_goals_is_refused(tmp_path: Path) -> None:
    with pytest.raises(toy.toy_sim.RouteError, match="differ"):
        toy.run(tmp_path, route="0,0,0;2,0,0;2,0,1")
