"""The knob catalogue a simulator image offers, and the files generated from it."""

import json
from pathlib import Path

import pytest
import yaml

from bagel_mcp.nav import catalogue
from bagel_mcp.nav import space as nav_space
from bagel_mcp.nav.runner import load_catalogue
from bagel_mcp.sink.publish.trials import contract
from test.nav.toy import SIM, TOY, scenario_params


def knobs(**changes: object) -> dict:
    body = yaml.safe_load((TOY / "knobs.yaml").read_text())
    return body | changes


def test_the_toy_catalogue_passes_the_runners_schema_loader(tmp_path: Path) -> None:
    schema_file, _ = catalogue.write(catalogue.load(TOY / "knobs.yaml"), tmp_path)
    schema = contract.load_param_schema(schema_file.read_bytes())
    assert schema["bagel"] == {"sut_port": 8080}
    assert set(schema["required"]) == set(nav_space.SCENARIO_PARAMS)
    assert {"max_vel_x", "lookahead", "correction_gain", "odom_drift"} <= set(schema["properties"])


def test_the_scenario_and_its_knobs_satisfy_the_schema(tmp_path: Path) -> None:
    catalogue.write(catalogue.load(TOY / "knobs.yaml"), tmp_path)
    schema, _ = load_catalogue(tmp_path)
    params = scenario_params() | {"lookahead": 0.6, "max_vel_x": 1, "odom_drift": 0.05}
    contract.validate_params(schema, params)
    with pytest.raises(ValueError, match="lookahead|above|maximum|outside|range"):
        contract.validate_params(schema, params | {"lookahead": 9.0})
    with pytest.raises(ValueError, match="omit a property"):
        contract.validate_params(schema, {k: v for k, v in params.items() if k != "route"})


def test_the_toy_space_fits_its_catalogue_and_baseline(tmp_path: Path) -> None:
    catalogue.write(catalogue.load(TOY / "knobs.yaml"), tmp_path)
    space = nav_space.load(TOY / "space.yaml")
    space.check_catalogue(*load_catalogue(tmp_path))
    space.check_baseline(yaml.safe_load((TOY / space.params_file).read_text()))
    assert space.grid_size() == 6


def test_every_knob_path_names_one_scalar_of_the_baseline() -> None:
    from bagel_mcp.nav import yamlpath

    baseline = yaml.safe_load((TOY / "baseline.yaml").read_text())
    for spec in catalogue.load(TOY / "knobs.yaml").knobs.values():
        for path in spec.paths:
            yamlpath.resolve(baseline, path)


def test_the_files_are_byte_stable(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    for folder in (first, second):
        catalogue.write(catalogue.load(TOY / "knobs.yaml"), folder)
    for name in (catalogue.SCHEMA_FILE, catalogue.KNOBS_FILE):
        assert (first / name).read_bytes() == (second / name).read_bytes()


def test_the_knob_map_has_what_the_space_checks(tmp_path: Path) -> None:
    catalogue.write(catalogue.load(TOY / "knobs.yaml"), tmp_path)
    mapping = json.loads((tmp_path / catalogue.KNOBS_FILE).read_text())
    assert mapping["lookahead"] == {"paths": ["controller.lookahead"], "type": "float"}
    assert "odom_drift" not in mapping  # a perturbation, not a knob


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"knobs": {"seed": {"paths": ["a.b"], "type": "float", "minimum": 0, "maximum": 1}}},
         "scenario param"),
        ({"knobs": {"Bad": {"paths": ["a.b"], "type": "float", "minimum": 0, "maximum": 1}}},
         "names match"),
        ({"knobs": {"k": {"paths": ["a.b"], "type": "float", "minimum": 2, "maximum": 1}}},
         "above maximum"),
        ({"knobs": {"k": {"paths": ["a.b"], "type": "float", "minimum": 0}}}, "needs minimum"),
        ({"knobs": {"k": {"paths": ["a.b"], "type": "int", "minimum": 0.5, "maximum": 3}}},
         "integer limits"),
        ({"knobs": {"k": {"paths": ["a.b"], "type": "enum"}}}, "needs it"),
        ({"knobs": {"k": {"paths": [], "type": "bool"}}}, "at least 1"),
        ({"params": {"lookahead": {"type": "number"}}}, "declared twice"),
        ({"params": {"candidate_bias": {"type": "number"}}}, "identity"),
        ({"sut_port": 0}, "greater than or equal to 1"),
    ],
)  # fmt: skip
def test_a_bad_catalogue_is_refused(change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        catalogue.Knobs.model_validate(knobs(**change))


def test_enum_bool_and_int_knobs_become_closed_properties() -> None:
    body = knobs(
        knobs={
            "mode": {"paths": ["a.mode"], "type": "enum", "values": ["fast", "safe"]},
            "smooth": {"paths": ["a.smooth"], "type": "bool"},
            "samples": {"paths": ["a.n"], "type": "int", "minimum": 1, "maximum": 9,
                        "render": "string"},
        },
        params={"label": {"type": "string", "max_length": 12}},
    )  # fmt: skip
    schema, mapping = catalogue.build(catalogue.Knobs.model_validate(body))
    contract.load_param_schema(json.dumps(schema).encode())
    assert schema["properties"]["mode"] == {"type": "string", "enum": ["fast", "safe"],
                                            "maxLength": 4}  # fmt: skip
    assert schema["properties"]["smooth"] == {"type": "boolean"}
    assert mapping["samples"] == {"paths": ["a.n"], "type": "int", "render": "string"}
    assert schema["properties"]["label"] == {"type": "string", "maxLength": 12}


def test_the_command_line_writes_both_files(tmp_path: Path) -> None:
    assert catalogue.main([str(TOY / "knobs.yaml"), str(tmp_path)]) == 0
    assert catalogue.main([str(tmp_path / "missing.yaml"), str(tmp_path)]) == 2


@pytest.mark.parametrize("dockerfile", sorted(SIM.glob("*/Dockerfile")))
def test_no_dockerfile_declares_a_volume(dockerfile: Path) -> None:
    """The runner refuses an image that declares a VOLUME."""
    lines = [line.strip().upper() for line in dockerfile.read_text().splitlines()]
    assert not [line for line in lines if line.startswith("VOLUME")]
