"""The search space: what may be tuned, and which candidates come out of it."""

import itertools
import pathlib
import subprocess
import sys
from collections.abc import Callable

import pytest
import yaml

from bagel_mcp.nav import space as nav_space
from bagel_mcp.nav import yamlpath
from bagel_mcp.sink.publish.trials import contract  # the runner's own validator

BASELINE = pathlib.Path(__file__).parent / "fixtures" / "nav2_params.yaml"
FOLLOW = "controller_server.ros__parameters.FollowPath"
INFLATION = [
    f"{name}.{name}.ros__parameters.inflation_layer.inflation_radius"
    for name in ("local_costmap", "global_costmap")
]


@pytest.fixture
def baseline() -> dict:
    return yaml.safe_load(BASELINE.read_text(encoding="utf-8"))


def knobs() -> dict:
    return {
        "max_vel_x": {
            "path": f"{FOLLOW}.vx_max",
            "type": "float",
            "range": [0.15, 0.50],
            "step": 0.05,
        },
        "inflation_radius": {"paths": INFLATION, "type": "float", "range": [0.3, 1.0]},
        "amcl_alpha1": {
            "path": "amcl.ros__parameters.alpha1",
            "type": "float",
            "range": [0.05, 0.8],
            "scale": "log",
        },
        "visualize": {"path": f"{FOLLOW}.visualize", "type": "bool"},
        "motion_model": {
            "path": f"{FOLLOW}.motion_model",
            "type": "enum",
            "values": ["DiffDrive", "Omni"],
        },
        "icp_iterations": {
            "path": "rtabmap.ros__parameters.Icp/Iterations",
            "type": "int",
            "range": [10, 50],
            "render": "string",
        },
    }


def make(**overrides: object) -> nav_space.Space:
    body = {
        "schema": "bagel.nav.space.v1",
        "params_file": "config/nav2_params.yaml",
        "knobs": knobs(),
    }
    body.update(overrides)
    return nav_space.parse(body)


def one(name: str, spec: dict) -> nav_space.Space:
    return make(knobs={name: spec})


def grid_space() -> nav_space.Space:
    full = knobs()
    return make(
        knobs={
            "max_vel_x": {**full["max_vel_x"], "range": [0.2, 0.3], "step": 0.05},
            "visualize": full["visualize"],
        }
    )


def test_load_from_file(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "space.yaml"
    path.write_text(
        yaml.safe_dump(
            {"schema": "bagel.nav.space.v1", "params_file": "p.yaml", "knobs": knobs()},
            sort_keys=False,
        )
    )
    loaded = nav_space.load(path)
    assert loaded.params_file == "p.yaml"
    assert list(loaded.knobs) == list(knobs())


@pytest.mark.parametrize(
    "spec",
    [
        {"type": "float", "range": [0.1, 0.5]},  # no path
        {"path": "a", "paths": ["b"], "type": "float", "range": [0.1, 0.5]},
        {"path": "a", "type": "float"},  # no range
        {"path": "a", "type": "float", "range": [0.5, 0.1]},
        {"path": "a", "type": "float", "range": [0.0, 0.5], "scale": "log"},
        {"path": "a", "type": "float", "range": [0.00001, 0.5]},  # not canonical for the runner
        {"path": "a", "type": "float", "range": [0.1, float("inf")]},
        {"path": "a", "type": "float", "range": [0.1, 0.5], "step": 0},
        {"path": "a", "type": "float", "range": [0.1, 0.5], "values": [1]},
        {"path": "a", "type": "int", "range": [1.5, 3]},
        {"path": "a", "type": "int", "range": [1, 3], "step": 0.5},
        {"path": "a", "type": "bool", "range": [0, 1]},
        {"path": "a", "type": "bool", "render": "string"},
        {"path": "a", "type": "enum"},
        {"path": "a", "type": "enum", "values": []},
        {"path": "a", "type": "enum", "values": ["x", "x"]},
        {"path": "a", "type": "enum", "values": [1, 2]},  # driver schema enums are strings
        {"path": "a", "type": "enum", "values": ["a\tb"]},
        {"path": "a", "type": "float", "range": [0.1, 0.5], "step": 0.00001},
        {"path": "a", "type": "float", "range": [0.1, 0.5], "extra": 1},
    ],
)
def test_malformed_knobs_refused(spec: dict) -> None:
    with pytest.raises(ValueError):
        one("knob", spec)


def test_unknown_top_level_key_refused() -> None:
    with pytest.raises(ValueError):
        make(objective="x")


@pytest.mark.parametrize("name", ["max_candidate_speed", "split", "scenarios_x", "experiment_1"])
def test_r7_names_refused_with_the_runners_wording(name: str) -> None:
    with pytest.raises(ValueError) as runner:
        contract.check_local_params({name: 1})
    with pytest.raises(ValueError) as local:
        one(name, {"path": "a", "type": "bool"})
    assert str(runner.value) in str(local.value)


@pytest.mark.parametrize("name", ["MaxVel", "1abc", "a" * 65, "seed", "world", "time_limit"])
def test_bad_or_reserved_names_refused(name: str) -> None:
    with pytest.raises(ValueError):
        one(name, {"path": "a", "type": "bool"})


def test_more_than_48_knobs_refused() -> None:
    spec = {"path": "a", "type": "bool"}
    assert len(make(knobs={f"k{i}": spec for i in range(48)}).knobs) == 48
    with pytest.raises(ValueError, match="48"):
        make(knobs={f"k{i}": spec for i in range(49)})


def test_baseline_check_passes_for_the_fixture(baseline: dict) -> None:
    make().check_baseline(baseline)


@pytest.mark.parametrize(
    "spec",
    [
        {"path": f"{FOLLOW}.max_vel_x", "type": "float", "range": [0.1, 0.5]},  # typo
        {"path": f"{FOLLOW}.visualize", "type": "float", "range": [0.1, 0.5]},
        {"path": f"{FOLLOW}.vx_max", "type": "int", "range": [1, 3]},
        {"path": f"{FOLLOW}.vx_max", "type": "bool"},
        {"path": f"{FOLLOW}.vx_max", "type": "enum", "values": ["a"]},
        {"path": f"{FOLLOW}.vx_max", "type": "float", "range": [0.1, 0.5], "render": "string"},
        {"path": "rtabmap.ros__parameters.Icp/Iterations", "type": "int", "range": [10, 50]},
        {"path": f"{FOLLOW}.motion_model", "type": "float", "range": [0.1, 0.5]},
    ],
)
def test_baseline_mismatch_refused_naming_the_path(baseline: dict, spec: dict) -> None:
    with pytest.raises(ValueError) as error:
        one("knob", spec).check_baseline(baseline)
    assert spec["path"] in str(error.value)


def test_a_float_knob_never_changes_an_integer_param(baseline: dict) -> None:
    # ROS 2 parameters are typed: an integer leaf is an integer parameter.
    path = "amcl.ros__parameters.max_particles"
    space = one("knob", {"path": path, "type": "float", "range": [500, 3000]})
    with pytest.raises(ValueError) as error:
        space.check_baseline(baseline)
    assert path in str(error.value)


@pytest.mark.parametrize("value", [2.0**53, -(2.0**53), 2**53])
def test_numbers_past_the_runners_safe_range_refused(value: float) -> None:
    with pytest.raises(ValueError):
        nav_space.number(value)
    assert nav_space.number(2.0**53 - 1) == 2**53 - 1


def test_two_knobs_on_one_value_refused(baseline: dict) -> None:
    spec = {"path": f"{FOLLOW}.visualize", "type": "bool"}
    with pytest.raises(ValueError, match="visualize"):
        make(knobs={"a": spec, "b": spec}).check_baseline(baseline)


def catalogue() -> tuple[dict, dict]:
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [],
        "bagel": {"sut_port": 8080},
        "properties": {
            "max_vel_x": {"type": "number", "minimum": 0.1, "maximum": 1},
            "inflation_radius": {"type": "number", "minimum": 0.1, "maximum": 2},
            "amcl_alpha1": {"type": "number", "minimum": 0.01, "maximum": 1},
            "visualize": {"type": "boolean"},
            "motion_model": {"type": "string", "enum": ["DiffDrive", "Omni", "Ackermann"]},
            "icp_iterations": {"type": "integer", "minimum": 1, "maximum": 100},
        },
    }
    entries = {}
    for name, spec in knobs().items():
        entry = {"paths": spec.get("paths") or [spec["path"]], "type": spec["type"]}
        if "render" in spec:
            entry["render"] = spec["render"]
        entries[name] = entry
    return schema, entries


def test_catalogue_check_passes() -> None:
    make().check_catalogue(*catalogue())


@pytest.mark.parametrize(
    "break_it",
    [
        lambda s, k: k.pop("max_vel_x"),
        lambda s, k: s["properties"].pop("max_vel_x"),
        lambda s, k: k["max_vel_x"].update(paths=["other.path"]),
        lambda s, k: k["inflation_radius"].update(paths=INFLATION[:1]),
        lambda s, k: k["max_vel_x"].update(type="int"),
        lambda s, k: k["icp_iterations"].pop("render"),
        lambda s, k: s["properties"]["max_vel_x"].update(maximum=0.4),
        lambda s, k: s["properties"]["max_vel_x"].update(minimum=0.2),
        lambda s, k: s["properties"]["max_vel_x"].update(type="integer"),
        lambda s, k: s["properties"]["motion_model"].update(enum=["DiffDrive"]),
        lambda s, k: s["properties"]["motion_model"].update(maxLength=4),
    ],
)
def test_catalogue_mismatch_refused(break_it: Callable) -> None:
    schema, entries = catalogue()
    break_it(schema, entries)
    with pytest.raises(ValueError):
        make().check_catalogue(schema, entries)


@pytest.mark.parametrize(
    "break_it",
    [
        lambda s: s.pop("properties"),
        lambda s: s["properties"]["max_vel_x"].pop("type"),
    ],
)
def test_incomplete_catalogue_schema_refused_naming_the_knob(break_it: Callable) -> None:
    schema, entries = catalogue()
    break_it(schema)
    with pytest.raises(ValueError, match="max_vel_x"):
        make().check_catalogue(schema, entries)


def test_r7_words_match_the_runners() -> None:
    assert nav_space._R7 == contract.R7_NAME_PARTS


def test_grid_size_and_order() -> None:
    space = grid_space()
    assert space.grid_size() == 6
    got = [(c.candidate_id, c.knobs) for c in space.grid(max_candidates=6)]
    expected = list(itertools.product([0.2, 0.25, 0.3], [False, True]))
    assert got == [
        (f"c{i:04d}", {"max_vel_x": v, "visualize": b})
        for i, (v, b) in enumerate(expected, start=1)
    ]


def test_grid_larger_than_the_budget_refused() -> None:
    with pytest.raises(ValueError, match="6"):
        grid_space().grid(max_candidates=5)


def test_grid_needs_a_step_for_floats() -> None:
    with pytest.raises(ValueError, match="step"):
        make().grid(max_candidates=10**9)


def test_grid_stops_at_the_last_step_inside_the_range() -> None:
    space = one("k", {"path": "a", "type": "float", "range": [0.1, 0.5], "step": 0.3})
    assert [c.knobs["k"] for c in space.grid(10)] == [0.1, 0.4]
    ints = one("k", {"path": "a", "type": "int", "range": [1, 3]})
    assert [c.knobs["k"] for c in ints.grid(10)] == [1, 2, 3]


def test_random_is_reproducible_prefix_stable_and_distinct() -> None:
    space = make()
    first = space.random(seed=7, count=20)
    assert first == space.random(seed=7, count=20)
    assert first[:5] == space.random(seed=7, count=5)
    assert first != space.random(seed=8, count=20)
    assert [c.candidate_id for c in first] == [f"c{i:04d}" for i in range(1, 21)]
    assert len({tuple(c.knobs.items()) for c in first}) == 20


def test_random_snaps_to_step_and_stays_in_range() -> None:
    values = {c.knobs["max_vel_x"] for c in make().random(seed=1, count=200)}
    allowed = {0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5}
    assert values <= allowed
    assert {0.15, 0.5} <= values


def test_random_log_scale_spreads_over_decades() -> None:
    space = one("k", {"path": "a", "type": "float", "range": [0.001, 1.0], "scale": "log"})
    values = [c.knobs["k"] for c in space.random(seed=3, count=300)]
    assert all(0.001 <= v <= 1.0 for v in values)
    assert 60 < sum(v < 0.01 for v in values) < 140  # a third, not the 1% a uniform draw gives


def test_random_on_a_small_space_returns_each_point_once() -> None:
    assert len(grid_space().random(seed=2, count=50)) == 6


@pytest.mark.parametrize(
    "spec",
    [
        {"path": "a", "type": "float", "range": [0.0, 2.0]},
        {"path": "a", "type": "float", "range": [-1.0, 1.0]},
        {"path": "a", "type": "float", "range": [0.0, 0.0002]},
    ],
)
def test_every_random_value_is_acceptable_to_the_runner(spec: dict) -> None:
    space = one("k", spec)
    envelope = space.envelope()
    contract._envelope(envelope)
    for candidate in space.random(seed=5, count=500):
        contract.check_local_params(candidate.knobs)
        contract._inside(candidate.knobs, envelope)


def test_every_candidate_passes_the_runner_and_lies_inside_the_envelope() -> None:
    space = make()
    envelope = space.envelope()
    contract._envelope(envelope)
    stepped = {**knobs()}
    stepped["inflation_radius"] = {**stepped["inflation_radius"], "step": 0.35}
    stepped["amcl_alpha1"] = {**stepped["amcl_alpha1"], "step": 0.25}
    stepped["icp_iterations"] = {**stepped["icp_iterations"], "step": 20}
    gridded = make(knobs=stepped)
    for candidate in [*space.random(seed=11, count=100), *gridded.grid(max_candidates=10**4)]:
        contract.check_local_params(candidate.knobs)
        contract._inside(candidate.knobs, gridded.envelope())


def test_envelope_covers_the_scenario_params_too() -> None:
    scenario = {"world": "tb3_sandbox", "route": "0,0,0;1,0,0", "seed": 11, "time_limit": 120}
    envelope = make().envelope(fixed=scenario)
    contract._envelope(envelope)
    params = {**make().random(seed=1, count=1)[0].knobs, **scenario}
    contract.check_local_params(params)
    contract._inside(params, envelope)
    with pytest.raises(ValueError):
        make().envelope(fixed={"max_vel_x": 1})  # a fixed param may not shadow a knob


def test_overrides_render_each_path(baseline: dict) -> None:
    space = make()
    overrides = space.overrides({"inflation_radius": 1, "icp_iterations": 20})
    assert overrides == {
        INFLATION[0]: 1.0,
        INFLATION[1]: 1.0,
        "rtabmap.ros__parameters.Icp/Iterations": "20",
    }
    assert type(overrides[INFLATION[0]]) is float  # ROS refuses an int for a double
    patched = yamlpath.patch(baseline, overrides)
    assert yamlpath.get(patched, INFLATION[1]) == 1.0
    assert space.overrides({}) == {}  # c0000: the file as it stands
    with pytest.raises(ValueError):
        space.overrides({"nope": 1})


def test_importing_the_modules_loads_nothing_from_sink() -> None:
    code = (
        "import sys\n"
        "from bagel_mcp.nav import objective, scenarios, space, yamlpath\n"
        "bad = [m for m in sys.modules if m.startswith('bagel_mcp.sink')]\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
