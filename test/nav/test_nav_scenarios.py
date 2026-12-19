"""Scenarios become flat trial params; the id never leaves the host."""

import pathlib

import pytest
import yaml

from bagel_mcp.nav import scenarios as nav_scenarios
from bagel_mcp.sink.publish.trials import contract  # the runner's own validator

EXAMPLE = """
schema: bagel.nav.scenarios.v1
world: tb3_sandbox
scenarios:
  - id: door-run
    start: [-2.0, -0.5, 0.0]
    goals: [[1.5, 0.5, 0.0], [0, 0, 1.5708]]
    seed: 11
    time_limit: 120
    goal_tolerance: 0.25
"""


def body(**changes: object) -> dict:
    data = yaml.safe_load(EXAMPLE)
    data["scenarios"][0].update(changes)
    return data


def test_to_params(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "scenarios.dev.yaml"
    path.write_text(EXAMPLE)
    loaded = nav_scenarios.load(path)
    params = loaded.to_params(loaded.scenarios[0])
    assert params == {
        "world": "tb3_sandbox",
        "route": "-2,-0.5,0;1.5,0.5,0;0,0,1.5708",
        "seed": 11,
        "time_limit": 120,
        "goal_tolerance": 0.25,
    }
    contract.check_local_params(params)
    assert "door-run" not in str(params)


def test_whole_numbers_are_sent_as_integers() -> None:
    loaded = nav_scenarios.parse(body(time_limit=90.0, goal_tolerance=1.0))
    params = loaded.to_params(loaded.scenarios[0])
    assert type(params["time_limit"]) is int and type(params["goal_tolerance"]) is int
    contract.check_local_params(params)


def test_declared_perturbations_pass_through() -> None:
    loaded = nav_scenarios.parse(body(odom_noise=0.02))
    params = loaded.to_params(loaded.scenarios[0], declared={"odom_noise"})
    assert params["odom_noise"] == 0.02
    with pytest.raises(ValueError, match="odom_noise") as refused:
        loaded.to_params(loaded.scenarios[0])
    assert "--catalogue" in str(refused.value)  # say where the declared names come from


@pytest.mark.parametrize(
    "changes",
    [
        {"start": [0, 0]},
        {"start": [0, 0, float("nan")]},
        {"goals": []},
        {"seed": 1.5},
        {"time_limit": 0},
        {"goal_tolerance": -0.1},
        {"goal_tolerance": 0.00001},
        {"id": "Door Run"},
        {"odom_noise": [1]},
        {"odom_noise": 2**53},
        {"odom_noise": "a\nb"},  # the runner refuses control characters
        {"odom_noise": "\U0001f916"},  # and anything past the Basic Multilingual Plane
        {"split_noise": 0.1},  # R7
        {"route": "1,2,3"},  # reserved: built from start and goals
        {"world": "other"},
    ],
)
def test_malformed_scenarios_refused(changes: dict) -> None:
    with pytest.raises(ValueError):
        nav_scenarios.parse(body(**changes))


def test_missing_field_and_unknown_top_level_key_refused() -> None:
    data = body()
    del data["scenarios"][0]["seed"]
    with pytest.raises(ValueError):
        nav_scenarios.parse(data)
    with pytest.raises(ValueError):
        nav_scenarios.parse({**body(), "extra": 1})


@pytest.mark.parametrize("world", ["", "a b", "x" * 257])
def test_bad_world_refused(world: str) -> None:
    with pytest.raises(ValueError):
        nav_scenarios.parse({**body(), "world": world})


def test_duplicate_ids_refused() -> None:
    data = body()
    data["scenarios"] *= 2
    with pytest.raises(ValueError, match="door-run"):
        nav_scenarios.parse(data)


def test_route_over_256_characters_refused_at_load() -> None:
    goals = [[1.234567, -1.234567, 3.141593]] * 9
    assert len(nav_scenarios.encode_route([0, 0, 0], goals[:8])) <= 256
    with pytest.raises(ValueError, match="256"):
        nav_scenarios.parse(body(goals=goals))


def test_route_drops_float_noise_and_negative_zero() -> None:
    assert nav_scenarios.encode_route([-0.0, 0.1 + 0.2, 2], [[1, 1, 0]]) == "0,0.3,2;1,1,0"
