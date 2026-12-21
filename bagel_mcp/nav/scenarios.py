"""Scenarios (``bagel.nav.scenarios.v1``): where the robot drives.

A scenario becomes flat trial params. Its id stays on the host.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr

from bagel_mcp.nav.space import SCENARIO_PARAMS, check_name, is_text, number

SCHEMA = "bagel.nav.scenarios.v1"
MAX_ROUTE = 256

_Number = StrictInt | StrictFloat
_Pose = tuple[_Number, _Number, _Number]


def encode_route(start: Sequence[float], goals: Sequence[Sequence[float]]) -> str:
    """Return ``"x,y,yaw;x,y,yaw;..."``, the start first."""

    def text(value: float) -> str:
        short = f"{value:.6f}".rstrip("0").rstrip(".")
        return "0" if short == "-0" else short

    route = ";".join(",".join(text(v) for v in pose) for pose in (start, *goals))
    if len(route) > MAX_ROUTE:
        raise ValueError(f"the route is {len(route)} characters; at most {MAX_ROUTE}.")
    return route


class Scenario(BaseModel):
    """One route. Extra keys are perturbations the simulator image declares."""

    model_config = ConfigDict(extra="allow", frozen=True, allow_inf_nan=False)

    id: StrictStr = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
    start: _Pose
    goals: tuple[_Pose, ...] = Field(min_length=1)
    seed: StrictInt = Field(ge=0, lt=2**53)
    time_limit: _Number = Field(gt=0)  # seconds in the recording's clock
    goal_tolerance: _Number = Field(ge=0.0001)

    def model_post_init(self, _context: object) -> None:
        """Check the perturbations and that the route fits."""
        for name, value in self.perturbations.items():
            check_name(name)
            if name in SCENARIO_PARAMS:
                raise ValueError(f"scenario {self.id}: {name} cannot be set here.")
            if type(value) in (int, float):
                number(value)
            elif type(value) is not bool and not is_text(value):
                raise ValueError(f"scenario {self.id}: {name} must be a number or short text.")
        number(self.time_limit), number(self.goal_tolerance)
        encode_route(self.start, self.goals)

    @property
    def perturbations(self) -> dict:
        """The extra keys."""
        return dict(self.model_extra or {})


class ScenarioSet(BaseModel):
    """A file of scenarios in one world."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_name: Literal["bagel.nav.scenarios.v1"] = Field(alias="schema")
    world: StrictStr = Field(pattern=r"^[A-Za-z0-9_.-]{1,256}$")
    scenarios: tuple[Scenario, ...] = Field(min_length=1)

    def model_post_init(self, _context: object) -> None:
        """Ids are unique."""
        ids = [s.id for s in self.scenarios]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            raise ValueError(f"scenario ids repeat: {', '.join(repeated)}.")

    def to_params(self, scenario: Scenario, declared: Collection[str] = ()) -> dict:
        """Return the trial params for one scenario.

        ``declared`` names the params the simulator image accepts; a perturbation
        outside it is refused, so a misspelled one cannot be silently ignored.
        """
        unknown = sorted(set(scenario.perturbations) - set(declared))
        if unknown:
            raise ValueError(
                f"scenario {scenario.id}: not declared: {', '.join(unknown)}. Declared params "
                "come from the driver's catalogue; pass tune --catalogue."
            )
        return {
            "world": self.world,
            "route": encode_route(scenario.start, scenario.goals),
            "seed": scenario.seed,
            "time_limit": number(scenario.time_limit),
            "goal_tolerance": number(scenario.goal_tolerance),
            **{
                name: number(value) if type(value) is float else value
                for name, value in scenario.perturbations.items()
            },
        }


def parse(body: object) -> ScenarioSet:
    """Validate a scenarios document."""
    return ScenarioSet.model_validate(body)


def load(path: str | Path) -> ScenarioSet:
    """Read a ``scenarios.yaml``."""
    return parse(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
