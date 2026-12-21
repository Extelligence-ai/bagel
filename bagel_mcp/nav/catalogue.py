"""A simulator image's catalogue: what a study may move, written for the driver image.

``knobs.yaml`` (``bagel.nav.knobs.v1``) lists the knobs a simulator offers, the YAML keys
each one sets, and the widest range allowed. ``build`` turns it into the two files the
driver image carries:

* ``trial-params.schema.json``: the closed schema the trial runner reads, with the knobs,
  the scenario params and any extra params a scenario may set;
* ``nav-knobs.json``: ``{knob: {paths, type, render}}``, which the driver uses to turn
  knob values into overrides and which ``Space.check_catalogue`` checks a study against.

Both files are bytes-stable for the same input, so the simulator image can carry a copy
and the driver can check the two agree.

python -m bagel_mcp.nav.catalogue knobs.yaml OUTPUT_DIR
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr

from bagel_mcp.nav.space import MAX_PARAMS, SCENARIO_PARAMS, check_name, number

SCHEMA = "bagel.nav.knobs.v1"
SCHEMA_FILE = "trial-params.schema.json"
KNOBS_FILE = "nav-knobs.json"
_MAX_TEXT = 256
_KINDS = {"float": "number", "int": "integer", "bool": "boolean", "enum": "string"}
_Number = StrictInt | StrictFloat

# The scenario params every driver takes, and the limits a trial's values must keep.
_SCENARIO = {
    "world": {"type": "string", "maxLength": _MAX_TEXT},
    "route": {"type": "string", "maxLength": _MAX_TEXT},
    "seed": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1},
    "time_limit": {"type": "number", "minimum": 0.001, "maximum": 86400},
    "goal_tolerance": {"type": "number", "minimum": 0.0001, "maximum": 100},
}


class KnobSpec(BaseModel):
    """One knob a study may move."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    paths: tuple[StrictStr, ...] = Field(min_length=1)
    type: Literal["float", "int", "bool", "enum"]
    render: Literal["string"] | None = None
    minimum: _Number | None = None
    maximum: _Number | None = None
    values: tuple[StrictStr, ...] | None = None

    def model_post_init(self, _context: object) -> None:
        """Check that the fields fit the type."""
        if self.type in ("float", "int"):
            if self.minimum is None or self.maximum is None or self.values is not None:
                raise ValueError("A numeric knob needs minimum and maximum, and takes no values.")
            if self.minimum > self.maximum:
                raise ValueError("minimum is above maximum.")
            number(self.minimum), number(self.maximum)
            if self.type == "int" and not (type(self.minimum) is int and type(self.maximum) is int):
                raise ValueError("An int knob needs integer limits.")
        else:
            if self.minimum is not None or self.maximum is not None or self.render:
                raise ValueError(f"A {self.type} knob takes no limits or render.")
            if (self.type == "enum") != (self.values is not None):
                raise ValueError("values is for enum knobs, and an enum knob needs it.")

    def schema(self) -> dict:
        """Return the trial-params property for this knob."""
        spec: dict = {"type": _KINDS[self.type]}
        if self.type in ("float", "int"):
            spec["minimum"], spec["maximum"] = number(self.minimum), number(self.maximum)
        elif self.type == "enum":
            spec["enum"] = list(self.values)
            spec["maxLength"] = max(map(len, self.values))
        return spec


class ParamSpec(BaseModel):
    """A param that is not a knob: a perturbation a scenario may set."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    type: Literal["number", "integer", "string", "boolean"]
    minimum: _Number | None = None
    maximum: _Number | None = None
    max_length: int | None = Field(default=None, ge=1, le=_MAX_TEXT)

    def model_post_init(self, _context: object) -> None:
        """Check that the fields fit the type."""
        numeric = self.type in ("number", "integer")
        if (self.minimum is not None or self.maximum is not None) and not numeric:
            raise ValueError("Only numbers take minimum and maximum.")
        if self.max_length is not None and self.type != "string":
            raise ValueError("Only strings take max_length.")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum is above maximum.")

    def schema(self) -> dict:
        """Return the trial-params property."""
        spec: dict = {"type": self.type}
        if self.minimum is not None:
            spec["minimum"] = number(self.minimum)
        if self.maximum is not None:
            spec["maximum"] = number(self.maximum)
        if self.max_length is not None:
            spec["maxLength"] = self.max_length
        return spec


class Knobs(BaseModel):
    """A simulator's catalogue."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_name: Literal["bagel.nav.knobs.v1"] = Field(alias="schema")
    sut_port: int = Field(ge=1, le=65535)
    knobs: dict[StrictStr, KnobSpec] = Field(min_length=1)
    params: dict[StrictStr, ParamSpec] = Field(default_factory=dict)

    def model_post_init(self, _context: object) -> None:
        """Check the names, and that nothing is declared twice."""
        names = [*self.knobs, *self.params]
        for name in names:
            check_name(name)
        clash = sorted({n for n in names if names.count(n) > 1 or n in SCENARIO_PARAMS})
        if clash:
            raise ValueError(f"declared twice, or a scenario param: {', '.join(clash)}.")
        if len(names) + len(SCENARIO_PARAMS) > MAX_PARAMS:
            raise ValueError(f"at most {MAX_PARAMS - len(SCENARIO_PARAMS)} knobs and params.")


def load(path: str | Path) -> Knobs:
    """Read a ``knobs.yaml``."""
    return Knobs.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def build(knobs: Knobs) -> tuple[dict, dict]:
    """Return ``(trial-params schema, nav-knobs map)``."""
    properties = {name: spec.schema() for name, spec in knobs.knobs.items()}
    properties |= {name: spec.schema() for name, spec in knobs.params.items()}
    properties |= {name: dict(spec) for name, spec in _SCENARIO.items()}
    schema = {
        "type": "object",
        "properties": dict(sorted(properties.items())),
        "required": sorted(_SCENARIO),
        "additionalProperties": False,
        "bagel": {"sut_port": knobs.sut_port},
    }
    mapping = {
        name: {
            "paths": list(spec.paths),
            "type": spec.type,
            **({"render": spec.render} if spec.render else {}),
        }
        for name, spec in sorted(knobs.knobs.items())
    }
    return schema, mapping


def _text(value: dict) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def write(knobs: Knobs, directory: str | Path) -> tuple[Path, Path]:
    """Write both files into ``directory`` and return their paths."""
    schema, mapping = build(knobs)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    schema_file, knobs_file = directory / SCHEMA_FILE, directory / KNOBS_FILE
    schema_file.write_text(_text(schema), encoding="utf-8")
    knobs_file.write_text(_text(mapping), encoding="utf-8")
    return schema_file, knobs_file


def main(argv: list[str] | None = None) -> int:
    """Write a catalogue's two files from a ``knobs.yaml``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("knobs", type=Path, help="knobs.yaml")
    parser.add_argument("output", type=Path, help="folder for the two files")
    args = parser.parse_args(argv)
    try:
        written = write(load(args.knobs), args.output)
    except (OSError, ValueError, yaml.YAMLError) as error:
        sys.stderr.write(f"error: {error}\n")
        return 2
    sys.stdout.write("".join(f"{path}\n" for path in written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
