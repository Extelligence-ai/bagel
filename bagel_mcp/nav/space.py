"""The search space (``bagel.nav.space.v1``): which params may move, and how far.

Candidate values are trial params: flat, named after the knobs, and written the way
the trial runner requires (a whole number is an integer; no exponent forms).
``overrides`` turns them back into typed YAML values.
"""

from __future__ import annotations

import itertools
import math
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr

from bagel_mcp.nav import yamlpath

SCHEMA = "bagel.nav.space.v1"
NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
# The runner refuses these words in a param name; repeated here, not imported,
# so the space works with no runner installed.
_R7 = frozenset(
    f"{word}{plural}"
    for word in ("experiment", "candidate", "split", "scenario")
    for plural in ("", "s")
)
# Params every trial already carries for the scenario.
SCENARIO_PARAMS = ("world", "route", "seed", "time_limit", "goal_tolerance")
MAX_PARAMS = 64
MAX_KNOBS = 48
_MAX_VALUES = 64
_MAX_STRING = 256
# Below this, Python writes a float with an exponent, which the runner refuses.
_SMALLEST = 1e-4
# Control characters and anything past the Basic Multilingual Plane, as the runner refuses.
_UNPRINTABLE = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff\U00010000-\U0010ffff]")

_Number = StrictInt | StrictFloat


def check_name(name: str) -> str:
    """Refuse a name the runner would not accept as a trial param."""
    if not NAME.fullmatch(name):
        raise ValueError(f"{name!r}: names match [a-z][a-z0-9_]{{0,63}}.")
    if set(name.split("_")) & _R7:
        raise ValueError(
            f"params.{name}: names must not carry experiment, candidate, split or scenario"
            " identity."
        )
    return name


def number(value: float) -> int | float:
    """Return a number in the one form the runner accepts."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{value} is not a finite number.")
        if value.is_integer():
            return number(int(value))
        if "e" in repr(value):
            raise ValueError(f"{value!r} is outside 0.0001 to 1e16; rescale the parameter.")
    elif abs(value) >= 2**53:
        raise ValueError(f"{value} is too large.")
    return value


def is_text(value: object) -> bool:
    """Whether ``value`` is a string the runner accepts as a param."""
    return isinstance(value, str) and len(value) <= _MAX_STRING and not _UNPRINTABLE.search(value)


def _tidy(value: float, low: float, high: float) -> int | float:
    """Clean float noise from a generated value and keep it acceptable and in range."""
    value = round(value, 10)
    if abs(value) < _SMALLEST:
        value = 0.0
    return number(min(max(value, low), high))


class Knob(BaseModel):
    """One tunable value, which may drive several YAML keys."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    path: StrictStr | None = None
    paths: tuple[StrictStr, ...] | None = None
    type: Literal["float", "int", "bool", "enum"]
    range: tuple[_Number, _Number] | None = None
    step: _Number | None = Field(default=None, gt=0)
    scale: Literal["linear", "log"] = "linear"
    values: tuple[StrictStr, ...] | None = None
    render: Literal["string"] | None = None

    def model_post_init(self, _context: object) -> None:
        """Check that the fields fit the type."""
        if (self.path is None) == (self.paths is None) or self.paths == ():
            raise ValueError("A knob has either path or paths.")
        if self.type in ("float", "int"):
            self._check_numeric()
            return
        if self.range is not None or self.step is not None or self.scale != "linear":
            raise ValueError(f"A {self.type} knob takes no range, step or scale.")
        if self.render is not None:
            raise ValueError("Only numbers can be rendered as strings.")
        if (self.type == "enum") != (self.values is not None):
            raise ValueError("values is for enum knobs, and an enum knob needs it.")
        if self.values is not None and (
            not 1 <= len(self.values) <= _MAX_VALUES
            or len(set(self.values)) != len(self.values)
            or not all(is_text(v) for v in self.values)
        ):
            raise ValueError("values lists 1 to 64 distinct short strings.")

    def _check_numeric(self) -> None:
        if self.range is None or self.values is not None:
            raise ValueError(f"A {self.type} knob needs a range and takes no values.")
        low, high = self.range
        if low > high:
            raise ValueError("range is [low, high].")
        number(low), number(high)
        if self.step is not None:
            number(self.step)
        if self.scale == "log" and low <= 0:
            raise ValueError("A log scale needs a range above zero.")
        given = (low, high) if self.step is None else (low, high, self.step)
        if self.type == "int" and any(type(v) is not int for v in given):
            raise ValueError("An int knob needs integer range and step.")

    @property
    def yaml_paths(self) -> tuple[str, ...]:
        """Every YAML path this knob writes."""
        return self.paths if self.paths is not None else (self.path,)

    def _last_step(self) -> int:
        low, high = self.range
        step = self.step or 1
        return math.floor((high - low) / step + 1e-9)

    def _at_step(self, index: int) -> int | float:
        low, high = self.range
        value = low + index * (self.step or 1)
        return value if self.type == "int" else _tidy(value, low, high)

    def grid_count(self, name: str) -> int:
        """Return how many grid points the knob has."""
        if self.type == "bool":
            return 2
        if self.type == "enum":
            return len(self.values)
        if self.type == "float" and self.step is None:
            raise ValueError(f"knob {name} needs a step before a grid is possible.")
        return self._last_step() + 1

    def grid_values(self, name: str) -> list:
        """Return the grid points, lowest first."""
        if self.type == "bool":
            return [False, True]
        if self.type == "enum":
            return list(self.values)
        return [self._at_step(i) for i in range(self.grid_count(name))]

    def draw(self, unit: float) -> object:
        """Map ``unit`` in [0, 1) onto the knob's range."""
        if self.type in ("bool", "enum"):
            choices = (False, True) if self.type == "bool" else self.values
            return choices[int(unit * len(choices))]
        return self._draw_number(unit)

    def _draw_number(self, unit: float) -> int | float:
        low, high = self.range
        stepped = self.step is not None or self.type == "int"
        if self.scale == "log":
            value = math.exp(math.log(low) + unit * (math.log(high) - math.log(low)))
            if not stepped:
                return _tidy(value, low, high)
            index = round((value - low) / (self.step or 1))
            return self._at_step(min(max(index, 0), self._last_step()))
        if self.type == "int":
            return self._at_step(int(unit * (self._last_step() + 1)))
        value = low + unit * (high - low)
        if not stepped:
            return _tidy(value, low, high)
        return self._at_step(min(round((value - low) / self.step), self._last_step()))

    def envelope(self) -> dict:
        """Return the range the runner enforces for this knob."""
        if self.type == "bool":
            return {"enum": [False, True]}
        if self.type == "enum":
            return {"enum": list(self.values)}
        return {"min": number(self.range[0]), "max": number(self.range[1])}


@dataclass(frozen=True)
class Candidate:
    """One set of knob values. ``c0000`` is the baseline and has none."""

    candidate_id: str
    knobs: dict


def candidate_id(index: int) -> str:
    """Return the id of the ``index``-th candidate."""
    return f"c{index:04d}"


def _candidates(rows: list[dict]) -> list[Candidate]:
    return [Candidate(candidate_id(i), row) for i, row in enumerate(rows, start=1)]


class Space(BaseModel):
    """A declared search space over one params file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_name: Literal["bagel.nav.space.v1"] = Field(alias="schema")
    params_file: StrictStr = Field(min_length=1)
    knobs: dict[StrictStr, Knob] = Field(min_length=1)

    def model_post_init(self, _context: object) -> None:
        """Check the knob names and how many there are."""
        if len(self.knobs) > MAX_KNOBS:
            raise ValueError(f"A space has at most {MAX_KNOBS} knobs.")
        for name in self.knobs:
            check_name(name)
            if name in SCENARIO_PARAMS:
                raise ValueError(f"knob {name} is the name of a scenario param.")

    def check_baseline(self, baseline: dict) -> None:
        """Refuse a space whose paths or types do not fit the baseline file."""
        seen: dict[tuple[str, ...], str] = {}
        for name, knob in self.knobs.items():
            for path in knob.yaml_paths:
                keys = yamlpath.resolve(baseline, path)
                if keys in seen:
                    raise ValueError(f"knobs {seen[keys]} and {name} both write {path!r}.")
                seen[keys] = name
                value = yamlpath.get(baseline, path)
                if not _fits(knob, value):
                    raise ValueError(
                        f"knob {name}: {path!r} holds {value!r},"
                        f" which is not a {knob.render or knob.type} value."
                    )

    def check_catalogue(self, schema: dict, catalogue: dict) -> None:
        """Refuse a space the driver image does not offer.

        ``schema`` is the image's trial param schema and ``catalogue`` its knob map,
        ``{name: {"paths": [...], "type": ..., "render": ...}}``.
        """
        kinds = {"float": "number", "int": "integer", "bool": "boolean", "enum": "string"}
        for name, knob in self.knobs.items():
            entry = catalogue.get(name)
            declared = schema.get("properties", {}).get(name)
            if entry is None or declared is None:
                raise ValueError(f"knob {name} is not in the driver's catalogue.")
            if (
                entry.get("type") != knob.type
                or entry.get("render") != knob.render
                or sorted(entry.get("paths", ())) != sorted(knob.yaml_paths)
                or declared.get("type") != kinds[knob.type]
            ):
                raise ValueError(f"knob {name}: type, render or paths differ from the catalogue.")
            if knob.range is not None and not (
                declared.get("minimum", -math.inf) <= knob.range[0]
                and knob.range[1] <= declared.get("maximum", math.inf)
            ):
                raise ValueError(f"knob {name}: range is outside the catalogue's.")
            if knob.values is not None and not (
                set(knob.values) <= set(declared.get("enum", knob.values))
                and max(map(len, knob.values)) <= declared.get("maxLength", _MAX_STRING)
            ):
                raise ValueError(f"knob {name}: values are outside the catalogue's.")

    def envelope(self, fixed: dict | None = None) -> dict:
        """Return the trial envelope.

        The runner requires a range for every param, so the scenario params of the
        trial are passed as ``fixed`` and pinned to their one value.
        """
        result = {name: knob.envelope() for name, knob in self.knobs.items()}
        for name, value in (fixed or {}).items():
            if name in result:
                raise ValueError(f"param {name} is both a knob and a fixed value.")
            result[name] = {"enum": [value]}
        if len(result) > MAX_PARAMS:
            raise ValueError(f"A trial has at most {MAX_PARAMS} params.")
        return result

    def overrides(self, values: dict) -> dict[str, object]:
        """Return ``{yaml path: typed value}`` for knob values."""
        unknown = sorted(set(values) - set(self.knobs))
        if unknown:
            raise ValueError(f"not knobs of this space: {', '.join(unknown)}.")
        return {
            path: yamlpath.render(value, self.knobs[name].type, self.knobs[name].render)
            for name, value in values.items()
            for path in self.knobs[name].yaml_paths
        }

    def grid_size(self) -> int:
        """Return the number of grid candidates."""
        return math.prod(knob.grid_count(name) for name, knob in self.knobs.items())

    def grid(self, max_candidates: int) -> list[Candidate]:
        """Return the whole grid, in declaration order with the last knob fastest."""
        size = self.grid_size()
        if size > max_candidates:
            raise ValueError(f"the grid has {size} candidates; the limit is {max_candidates}.")
        axes = [knob.grid_values(name) for name, knob in self.knobs.items()]
        return _candidates(
            [dict(zip(self.knobs, row, strict=True)) for row in itertools.product(*axes)]
        )

    def random(self, seed: int, count: int) -> list[Candidate]:
        """Return up to ``count`` distinct candidates, a pure function of space and seed.

        A shorter list is a prefix of a longer one. A space with fewer points than
        ``count`` yields fewer candidates.
        """
        generator = random.Random(seed)  # noqa: S311 -- reproducible search
        rows: dict[tuple, dict] = {}
        for _ in range(count * 50):
            if len(rows) >= count:
                break
            # Only random() is used: its sequence is stable across Python versions.
            row = {name: knob.draw(generator.random()) for name, knob in self.knobs.items()}
            rows.setdefault(tuple(row.values()), row)
        return _candidates(list(rows.values()))


def _fits(knob: Knob, value: object) -> bool:
    if knob.render == "string":
        try:
            return isinstance(value, str) and math.isfinite(
                int(value) if knob.type == "int" else float(value)
            )
        except ValueError:
            return False
    if knob.type == "float":
        return type(value) is float
    if knob.type == "int":
        return type(value) is int
    return type(value) is (bool if knob.type == "bool" else str)


def parse(body: object) -> Space:
    """Validate a space document."""
    return Space.model_validate(body)


def load(path: str | Path) -> Space:
    """Read a ``space.yaml``."""
    return parse(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
