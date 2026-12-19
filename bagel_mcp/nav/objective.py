"""The objective (``bagel.nav.objective.v1``): hard requirements and a weighted sum.

Lower values are better. A score that is absent is never read as zero: the
evaluation has no value and is infeasible.

Requirements hold for every single run; ``aggregate`` only decides how values are
combined across repeats and then across scenarios.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

SCHEMA = "bagel.nav.objective.v1"
SCORE_NAMES = frozenset(
    {
        "loc_jump_count",
        "loc_jump_max_m",
        "loc_jump_max_deg",
        "loc_correction_per_m",
        "loc_error_rmse_m",
        "loc_error_max_m",
        "freeze_count",
        "freeze_seconds",
        "collision_stop_count",
        "collision_stop_seconds",
        "recovery_count",
        "path_dev_mean_m",
        "path_dev_p95_m",
        "path_dev_max_m",
        "path_length_ratio",
        "time_to_goal_s",
        "goal_reached",
        "goals_reached_fraction",
        "min_obstacle_distance_m",
    }
)


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, strict=True)


class Bound(_Closed):
    """A hard requirement on one score."""

    min: float | None = None
    max: float | None = None

    def model_post_init(self, _context: object) -> None:
        """Require at least one limit, in order."""
        if self.min is None and self.max is None:
            raise ValueError("A requirement needs min or max.")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("A requirement has min above max.")


class Term(_Closed):
    """One weighted score: ``weight * value / scale``."""

    weight: float = Field(gt=0)
    scale: float = Field(gt=0)


class Aggregate(_Closed):
    """How run values combine: repeats first, then scenarios."""

    scenarios: Literal["mean", "worst"] = "mean"
    repeats: Literal["mean", "worst"] = "worst"


@dataclass(frozen=True)
class Violation:
    """One unmet requirement, or one score that was needed and absent."""

    score: str
    kind: Literal["min", "max", "missing"]
    limit: float | None = None
    got: float | None = None

    @property
    def excess(self) -> float:
        """How far past the limit, relative to the limit."""
        if self.got is None or self.limit is None:
            return math.inf
        return abs(self.got - self.limit) / (abs(self.limit) or 1.0)


@dataclass(frozen=True)
class Evaluation:
    """What one run, or one candidate over its runs, is worth."""

    value: float | None
    feasible: bool
    violations: tuple[Violation, ...] = ()

    @property
    def missing(self) -> tuple[str, ...]:
        """Scores the objective needs that were absent."""
        return tuple(v.score for v in self.violations if v.kind == "missing")

    def sort_key(self) -> tuple:
        """Feasible before infeasible; then by value, or by how badly it fails."""
        if self.feasible:
            return (0, 0, self.value)
        return (1, len(self.violations), sum(v.excess for v in self.violations))


def _combine(values: Sequence[float], how: str) -> float:
    # Lower is better, so the worst value is the largest.
    return max(values) if how == "worst" else math.fsum(values) / len(values)


class Objective(_Closed):
    """A declared objective."""

    schema_name: Literal["bagel.nav.objective.v1"] = Field(alias="schema")
    require: dict[str, Bound] = Field(default_factory=dict)
    minimize: dict[str, Term] = Field(default_factory=dict)
    maximize: dict[str, Term] = Field(default_factory=dict)
    aggregate_: Aggregate = Field(default_factory=Aggregate, alias="aggregate")

    def model_post_init(self, _context: object) -> None:
        """Accept only known score names, each weighted one way."""
        unknown = sorted(self.score_names() - SCORE_NAMES)
        if unknown:
            raise ValueError(f"unknown score names: {', '.join(unknown)}.")
        if set(self.minimize) & set(self.maximize):
            raise ValueError("A score is minimized or maximized, not both.")
        if not self.score_names():
            raise ValueError("An objective needs require, minimize or maximize.")

    def score_names(self) -> set[str]:
        """Every score the objective reads."""
        return {*self.require, *self.minimize, *self.maximize}

    def evaluate(self, scores: Mapping[str, object]) -> Evaluation:
        """Judge one run's flat scores."""
        known = {
            name: float(scores[name])
            for name in self.score_names()
            if isinstance(scores.get(name), int | float)
            and not isinstance(scores[name], bool)
            and math.isfinite(scores[name])
        }
        violations = [
            Violation(name, "missing") for name in sorted(self.score_names() - set(known))
        ]
        for name, bound in self.require.items():
            got = known.get(name)
            if got is None:
                continue
            if bound.min is not None and got < bound.min:
                violations.append(Violation(name, "min", bound.min, got))
            if bound.max is not None and got > bound.max:
                violations.append(Violation(name, "max", bound.max, got))
        value = None
        if len(known) == len(self.score_names()):
            value = math.fsum(
                sign * term.weight * known[name] / term.scale
                for sign, terms in ((1, self.minimize), (-1, self.maximize))
                for name, term in terms.items()
            )
        return Evaluation(value, not violations, tuple(violations))

    def aggregate(self, runs: Mapping[str, Sequence[Evaluation]]) -> Evaluation:
        """Combine a candidate's runs, given per scenario as one evaluation per repeat."""
        return combine(runs, self.aggregate_)


def combine(runs: Mapping[str, Sequence[Evaluation]], how: Aggregate) -> Evaluation:
    """Combine runs the way ``how`` says: repeats first, then scenarios."""
    if not runs or not all(runs.values()):
        raise ValueError("Every scenario needs at least one run.")
    worst: dict[tuple[str, str], Violation] = {}
    for evaluation in itertools.chain.from_iterable(runs.values()):
        for violation in evaluation.violations:
            key = (violation.score, violation.kind)
            if key not in worst or violation.excess > worst[key].excess:
                worst[key] = violation
    value = None
    if all(e.value is not None for repeats in runs.values() for e in repeats):
        value = _combine(
            [_combine([e.value for e in repeats], how.repeats) for repeats in runs.values()],
            how.scenarios,
        )
    return Evaluation(value, not worst, tuple(worst.values()))


def order(candidates: Iterable[tuple[str, Evaluation]]) -> list[tuple[str, Evaluation]]:
    """Return ``(id, evaluation)`` pairs best first; ties keep their given order."""
    return sorted(candidates, key=lambda item: item[1].sort_key())


def parse(body: object) -> Objective:
    """Validate an objective document."""
    return Objective.model_validate(body)


def load(path: str | Path) -> Objective:
    """Read an ``objective.yaml``."""
    return parse(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
