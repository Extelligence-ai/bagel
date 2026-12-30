"""What the loop needs from a trial runner, and nothing about how trials run.

The study and the holdout talk to a ``TrialRunner``; only ``runner.py`` knows the
experiment runner's local backend, so a study can be tested against a formula.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from bagel_mcp.nav.scenarios import Scenario, ScenarioSet
from bagel_mcp.nav.space import Candidate

# The driver or the software under test failed in a way the settings may have caused.
CRASH_CLASSES = ("timeout", "sut_exited", "driver_error", "oom", "pids_exceeded")
MAX_SEED = 2**53 - 1


@dataclass(frozen=True)
class TrialResult:
    """What one trial produced.

    ``ok``: it ran to the end and was scored (some scores may be absent);
    ``crashed``: the settings made the stack fail (``exit_class`` says how);
    ``infrastructure``: nothing can be said about the candidate.
    """

    kind: Literal["ok", "crashed", "infrastructure"]
    scores: dict[str, float] = field(default_factory=dict)
    score_status: dict[str, str] = field(default_factory=dict)
    exit_class: str | None = None
    execution_id: str | None = None
    run_id: str | None = None
    recording: Path | None = None
    recording_sha256: str | None = None
    baseline_sha256: str | None = None
    detail: str = ""


class TrialRunner(Protocol):
    """Run one candidate on one scenario's params."""

    declared_params: Collection[str]  # params the simulator image accepts beyond the knobs

    def run(self, candidate: Candidate, scenario_params: dict) -> TrialResult:
        """Run one trial; never raise for a trial that merely failed."""

    def describe(self) -> dict:
        """Return what identifies the runner (image digests, limits) for the study record."""


def scenario_params(
    scenarios: ScenarioSet, scenario: Scenario, repeat: int, declared: Collection[str] = ()
) -> dict:
    """Return a scenario's trial params; each repeat after the first drives with a new seed."""
    params = scenarios.to_params(scenario, declared)
    params["seed"] = (scenario.seed + repeat) % MAX_SEED
    return params


class InfrastructureError(RuntimeError):
    """Trials could not run, so nothing can be said about the candidate."""


def run_checked(runner: TrialRunner, candidate: Candidate, params: dict) -> TrialResult:
    """Run a trial; an infrastructure failure is retried once, then raised."""
    for _ in range(2):
        result = runner.run(candidate, params)
        if result.kind != "infrastructure":
            return result
    raise InfrastructureError(result.detail or "the trial runner failed twice")
