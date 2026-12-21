"""The YAML path resolver: a typo must never tune nothing."""

import pathlib

import pytest
import yaml

from bagel_mcp.nav import yamlpath

BASELINE = pathlib.Path(__file__).parent / "fixtures" / "nav2_params.yaml"


@pytest.fixture
def baseline() -> dict:
    return yaml.safe_load(BASELINE.read_text(encoding="utf-8"))


def test_nested_keys(baseline: dict) -> None:
    path = "controller_server.ros__parameters.FollowPath.vx_max"
    assert yamlpath.get(baseline, path) == 0.5


def test_flat_dotted_key(baseline: dict) -> None:
    path = "controller_server.ros__parameters.general_goal_checker.xy_goal_tolerance"
    assert yamlpath.get(baseline, path) == 0.25


def test_key_with_slash(baseline: dict) -> None:
    assert yamlpath.get(baseline, "rtabmap.ros__parameters.Icp/Iterations") == "30"


@pytest.mark.parametrize(
    "path",
    [
        "controller_server.ros__parameters.FollowPath.max_vel_x",  # no such key
        "controller_server.ros__parameters.FollowPath",  # not a scalar
        "controller_server.ros__parameters.controller_plugins",  # not a scalar
        "controller_server.ros__parameters.FollowPath.vx_max.deeper",
        "",
    ],
)
def test_zero_matches_refused_with_the_path(baseline: dict, path: str) -> None:
    with pytest.raises(yamlpath.PathError) as error:
        yamlpath.get(baseline, path)
    assert repr(path) in str(error.value)


def test_several_matches_refused_with_the_path() -> None:
    doc = {"a": {"b.c": 1, "b": {"c": 2}}}
    with pytest.raises(yamlpath.PathError) as error:
        yamlpath.get(doc, "a.b.c")
    assert "'a.b.c'" in str(error.value)
    assert "2" in str(error.value)


def test_patch_changes_only_the_named_values(baseline: dict) -> None:
    original = yaml.safe_load(BASELINE.read_text(encoding="utf-8"))
    patched = yamlpath.patch(
        baseline,
        {
            "controller_server.ros__parameters.FollowPath.vx_max": 0.3,
            "controller_server.ros__parameters.general_goal_checker.xy_goal_tolerance": 0.1,
        },
    )
    assert baseline == original  # the baseline is never written
    assert yamlpath.get(patched, "controller_server.ros__parameters.FollowPath.vx_max") == 0.3
    patched["controller_server"]["ros__parameters"]["FollowPath"]["vx_max"] = 0.5
    patched["controller_server"]["ros__parameters"]["general_goal_checker.xy_goal_tolerance"] = 0.25
    assert patched == original


def test_patch_does_not_leak_through_yaml_aliases() -> None:
    doc = yaml.safe_load("local: &layer {radius: 0.7}\nglobal: *layer\n")
    patched = yamlpath.patch(doc, {"local.radius": 0.4})
    assert patched == {"local": {"radius": 0.4}, "global": {"radius": 0.7}}


def test_patch_refuses_two_paths_to_one_value() -> None:
    doc = {"a": {"b": 1}, "c": 2}
    with pytest.raises(yamlpath.PathError):
        yamlpath.patch(doc, {"a.b": 3, "a..b": 4})
    shared = yaml.safe_load("x: &s {r: 1}\ny: *s\n")
    assert yamlpath.patch(shared, {"x.r": 2, "y.r": 3}) == {"x": {"r": 2}, "y": {"r": 3}}


@pytest.mark.parametrize(
    ("value", "kind", "render", "expected"),
    [
        (1, "float", None, 1.0),
        (0.35, "float", None, 0.35),
        (30, "int", None, 30),
        (30, "int", "string", "30"),
        (1, "float", "string", "1.0"),
        (True, "bool", None, True),
        ("Ackermann", "enum", None, "Ackermann"),
    ],
)
def test_render_keeps_the_ros_parameter_type(
    value: object, kind: str, render: str | None, expected: object
) -> None:
    result = yamlpath.render(value, kind, render)
    assert result == expected
    assert type(result) is type(expected)


def test_module_needs_only_stdlib_and_pyyaml() -> None:
    # The simulator image copies this one file, so it may not import anything else of ours.
    import ast
    import sys

    tree = ast.parse(pathlib.Path(yamlpath.__file__).read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"yaml"}
