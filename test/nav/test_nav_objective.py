"""The objective: what good looks like, computed and never guessed."""

import pathlib

import numpy as np
import pytest
import yaml

from bagel_mcp.nav import objective as nav_objective

EXAMPLE = """
schema: bagel.nav.objective.v1
require:
  goals_reached_fraction: {min: 1.0}
  collision_stop_count:   {max: 2}
minimize:
  time_to_goal_s:     {weight: 1.0, scale: 60}
  path_dev_p95_m:     {weight: 1.0, scale: 0.25}
  freeze_seconds:     {weight: 2.0, scale: 5}
  loc_error_rmse_m:   {weight: 2.0, scale: 0.10}
aggregate: {scenarios: mean, repeats: worst}
"""


def example() -> nav_objective.Objective:
    return nav_objective.parse(yaml.safe_load(EXAMPLE))


def scores(**overrides: object) -> dict:
    base = {
        "goals_reached_fraction": 1.0,
        "collision_stop_count": 0.0,
        "time_to_goal_s": 30.0,
        "path_dev_p95_m": 0.25,
        "freeze_seconds": 5.0,
        "loc_error_rmse_m": 0.05,
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def test_weighted_sum_of_value_over_scale() -> None:
    result = example().evaluate(scores())
    assert result.value == pytest.approx(0.5 + 1.0 + 2.0 + 1.0)
    assert result.feasible
    assert result.violations == ()


def test_maximize_flips_the_sign() -> None:
    objective = nav_objective.parse(
        {
            "schema": "bagel.nav.objective.v1",
            "maximize": {"min_obstacle_distance_m": {"weight": 2, "scale": 0.5}},
        }
    )
    assert objective.evaluate({"min_obstacle_distance_m": 0.25}).value == pytest.approx(-1.0)


def test_violated_requirements_make_it_infeasible() -> None:
    result = example().evaluate(scores(goals_reached_fraction=0.5, collision_stop_count=3))
    assert not result.feasible
    assert {(v.score, v.kind) for v in result.violations} == {
        ("goals_reached_fraction", "min"),
        ("collision_stop_count", "max"),
    }
    assert result.value is not None


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, "3"])
def test_a_missing_score_is_unscored_never_zero(bad: object) -> None:
    given = scores()
    if bad is None:
        del given["time_to_goal_s"]
    else:
        given["time_to_goal_s"] = bad
    result = example().evaluate(given)
    assert result.value is None
    assert not result.feasible
    assert result.missing == ("time_to_goal_s",)
    assert [(v.score, v.kind) for v in result.violations] == [("time_to_goal_s", "missing")]


def test_numpy_floats_are_scores() -> None:
    given = {name: np.float64(value) for name, value in scores().items()}
    result = example().evaluate(given)
    assert result.missing == ()
    assert result.value == example().evaluate(scores()).value


def test_a_missing_required_score_is_unscored() -> None:
    result = example().evaluate(scores(collision_stop_count=None))
    assert result.value is None
    assert result.missing == ("collision_stop_count",)


def test_score_names_lists_what_the_objective_needs() -> None:
    assert example().score_names() == {
        "goals_reached_fraction",
        "collision_stop_count",
        "time_to_goal_s",
        "path_dev_p95_m",
        "freeze_seconds",
        "loc_error_rmse_m",
    }


@pytest.mark.parametrize(
    "body",
    [
        {"minimize": {"speed": {"weight": 1, "scale": 1}}},  # not a score name
        {"require": {"speed": {"max": 1}}},
        {"require": {"recovery_count": {}}},
        {"require": {"recovery_count": {"min": 3, "max": 1}}},
        {"require": {"recovery_count": {"equals": 1}}},
        {"minimize": {"recovery_count": {"weight": 0, "scale": 1}}},
        {"minimize": {"recovery_count": {"weight": 1, "scale": 0}}},
        {"minimize": {"recovery_count": {"weight": 1}}},
        {
            "minimize": {"recovery_count": {"weight": 1, "scale": 1}},
            "maximize": {"recovery_count": {"weight": 1, "scale": 1}},
        },
        {"require": {"recovery_count": {"max": True}}},
        {},  # nothing to judge
        {"require": {"recovery_count": {"max": 1}}, "expression": "a + b"},
        {"require": {"recovery_count": {"max": 1}}, "aggregate": {"repeats": "median"}},
    ],
)
def test_closed_schema(body: dict) -> None:
    with pytest.raises(ValueError):
        nav_objective.parse({"schema": "bagel.nav.objective.v1", **body})


def test_wrong_schema_name_refused() -> None:
    with pytest.raises(ValueError):
        nav_objective.parse({"schema": "v2", "require": {"recovery_count": {"max": 1}}})


def test_load_from_file(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "objective.yaml"
    path.write_text(EXAMPLE)
    assert nav_objective.load(path) == example()


def test_aggregate_takes_the_worst_repeat_then_the_mean_scenario() -> None:
    objective = example()
    runs = {
        "a": [
            objective.evaluate(scores(time_to_goal_s=30.0)),
            objective.evaluate(scores(time_to_goal_s=60.0)),
        ],
        "b": [objective.evaluate(scores(time_to_goal_s=90.0))],
    }
    result = objective.aggregate(runs)
    assert result.value == pytest.approx((5.0 + 5.5) / 2)
    assert result.feasible


def test_aggregate_can_use_mean_repeats_and_worst_scenario() -> None:
    body = yaml.safe_load(EXAMPLE)
    body["aggregate"] = {"scenarios": "worst", "repeats": "mean"}
    objective = nav_objective.parse(body)
    runs = {
        "a": [
            objective.evaluate(scores(time_to_goal_s=60.0)),
            objective.evaluate(scores(time_to_goal_s=120.0)),
        ],
        "b": [objective.evaluate(scores(time_to_goal_s=60.0))],
    }
    assert objective.aggregate(runs).value == pytest.approx(1.5 + 4.0)


def test_aggregate_maximize_worst_is_the_smallest_reading() -> None:
    objective = nav_objective.parse(
        {
            "schema": "bagel.nav.objective.v1",
            "maximize": {"min_obstacle_distance_m": {"weight": 1, "scale": 1}},
        }
    )
    runs = {"a": [objective.evaluate({"min_obstacle_distance_m": v}) for v in (0.4, 0.1)]}
    assert objective.aggregate(runs).value == pytest.approx(-0.1)


def test_one_bad_run_makes_the_candidate_infeasible() -> None:
    objective = example()
    runs = {
        "a": [objective.evaluate(scores()), objective.evaluate(scores(collision_stop_count=3))],
        "b": [objective.evaluate(scores(collision_stop_count=5))],
    }
    result = objective.aggregate(runs)
    assert not result.feasible
    assert len(result.violations) == 1  # one requirement, reported at its worst
    assert result.violations[0].got == 5


def test_one_unscored_run_leaves_the_candidate_without_a_value() -> None:
    objective = example()
    runs = {"a": [objective.evaluate(scores()), objective.evaluate({})]}
    result = objective.aggregate(runs)
    assert result.value is None
    assert not result.feasible


@pytest.mark.parametrize("runs", [{}, {"a": []}])
def test_aggregate_of_nothing_refused(runs: dict) -> None:
    with pytest.raises(ValueError):
        example().aggregate(runs)


def test_total_order() -> None:
    objective = example()
    named = {
        "crashed": {},
        "two_violations": scores(goals_reached_fraction=0.5, collision_stop_count=3),
        "far": scores(collision_stop_count=10),
        "near": scores(collision_stop_count=3),
        "slow": scores(time_to_goal_s=90.0),
        "tie_first": scores(),
        "tie_second": scores(),
    }
    evaluations = [(name, objective.evaluate(given)) for name, given in named.items()]
    assert [name for name, _ in nav_objective.order(evaluations)] == [
        "tie_first",
        "tie_second",
        "slow",
        "near",
        "far",
        "two_violations",
        "crashed",
    ]


def test_score_names_are_the_scorers() -> None:
    from bagel_mcp.nav import scores

    assert nav_objective.SCORE_NAMES == set(scores.SCORE_NAMES)
