"""A trial runner that maps knobs to scores by formula, for the loop's tests."""

from collections.abc import Callable, Collection
from pathlib import Path

from bagel_mcp.nav import objective as nav_objective
from bagel_mcp.nav.space import Candidate
from bagel_mcp.nav.trial import TrialResult

BASELINE_SHA = "cd" * 32


def objective() -> nav_objective.Objective:
    return nav_objective.parse(
        {
            "schema": "bagel.nav.objective.v1",
            "require": {"goals_reached_fraction": {"min": 1.0}},
            "minimize": {"time_to_goal_s": {"weight": 1.0, "scale": 10}},
            "aggregate": {"scenarios": "mean", "repeats": "worst"},
        }
    )


class FormulaRunner:
    """``time_to_goal_s = formula(knobs)`` plus seed-driven noise; every call is recorded."""

    declared_params: Collection[str] = ()

    def __init__(  # noqa: PLR0913 -- test knobs
        self,
        formula: Callable[[dict], float],
        *,
        noise: float = 0.0,
        outcome: Callable[[int, Candidate, dict], TrialResult | None] | None = None,
        recordings: Path | None = None,
        baseline_sha256: str | None = None,
        interrupt_after: int | None = None,
    ) -> None:
        self.formula, self.noise, self.outcome = formula, noise, outcome
        self.recordings, self.baseline_sha256 = recordings, baseline_sha256
        self.interrupt_after = interrupt_after
        self.calls: list[tuple[str, dict]] = []

    def describe(self) -> dict:
        return {"driver_image": "driver@sha256:" + "a" * 64, "limits": {"wall_seconds": 600}}

    def run(self, candidate: Candidate, scenario_params: dict) -> TrialResult:
        if self.interrupt_after is not None and len(self.calls) >= self.interrupt_after:
            raise KeyboardInterrupt
        index = len(self.calls)
        self.calls.append((candidate.candidate_id, scenario_params))
        if self.outcome and (special := self.outcome(index, candidate, scenario_params)):
            return special
        seed = scenario_params["seed"]
        value = self.formula(candidate.knobs) + self.noise * ((seed * 2654435761) % 1000) / 1000
        recording = None
        if self.recordings is not None:
            recording = self.recordings / f"rec_{index:04d}.mcap"
            recording.write_bytes(b"recording")
        return TrialResult(
            "ok",
            scores={"time_to_goal_s": value, "goals_reached_fraction": 1.0},
            exit_class="ok",
            execution_id=f"exe_{index:032x}",
            run_id=f"local:{index:032x}",
            recording=recording,
            recording_sha256=f"{index:064x}",
            baseline_sha256=self.baseline_sha256,
        )
