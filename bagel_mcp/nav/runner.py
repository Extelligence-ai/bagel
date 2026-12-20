"""Run navigation trials on the experiment runner's local backend, and score them.

This is the only navigation module that imports the runner. Everything else reaches
trials through ``bagel_mcp.nav.trial``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Collection
from pathlib import Path

from bagel_mcp.nav import scores as nav_scores
from bagel_mcp.nav.space import Candidate, Space
from bagel_mcp.nav.trial import CRASH_CLASSES, TrialResult
from bagel_mcp.sink.publish.trials import contract
from bagel_mcp.sink.publish.trials.engine import EngineError
from bagel_mcp.sink.publish.trials.isolation import IsolationError
from bagel_mcp.sink.publish.trials.local import LocalBackend, LocalRefusedError, LocalTrial
from bagel_mcp.sink.publish.trials.profile import TrialProfile

RECORDING = "recording.mcap"
RESULT = "result.json"
_INFRASTRUCTURE = (EngineError, IsolationError, LocalRefusedError, TimeoutError, OSError)


class NavScorer:
    """The runner's ``Scorer``: flat named numbers, with unavailable scores left out.

    The runner scores a private copy of the outputs and keeps only the numbers, so what
    else a trial yields (the report's statuses, the recording's hash, what the driver
    says about the baseline) is held here for ``NavRunner`` to collect.
    """

    name = "nav"

    def __init__(self, config: nav_scores.NavConfig | None = None) -> None:
        """Remember the scoring configuration."""
        self.config = config or nav_scores.NavConfig()
        self.last: dict | None = None

    def score(self, artifacts: Path, manifest: dict) -> dict[str, float]:
        """Score ``artifacts/recording.mcap``."""
        self.last = None
        recording = artifacts / RECORDING
        if not recording.is_file():
            raise FileNotFoundError(f"the driver wrote no {RECORDING}")
        report = nav_scores.score(recording, self.config)
        entries = report["scores"]
        flat = {
            name: float(entry["value"])
            for name, entry in entries.items()
            if isinstance(entry["value"], int | float)
            and not isinstance(entry["value"], bool)
            and math.isfinite(entry["value"])
        }
        self.last = {
            "status": {name: entry["status"] for name, entry in entries.items()},
            "sha256": hashlib.sha256(recording.read_bytes()).hexdigest(),
            "baseline_sha256": _baseline_hash(artifacts / RESULT),
        }
        return flat


def _baseline_hash(path: Path) -> str | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("baseline_sha256")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


class NavRunner:
    """Run (candidate, scenario) trials, one at a time, through a ``LocalBackend``."""

    def __init__(  # noqa: PLR0913 -- one runner, one set of images and limits
        self,
        backend: LocalBackend,
        space: Space,
        *,
        driver_image: str,
        software_image: str,
        limits: dict,
        declared_params: Collection[str] = (),
        timeout: float | None = None,
        runtime_class: str = "candidate",
    ) -> None:
        """Bind a backend whose scorer is a ``NavScorer``."""
        if not isinstance(backend.scorer, NavScorer):
            raise TypeError("The backend's scorer must be a NavScorer.")
        self.backend = backend
        self.space = space
        self.driver_image = driver_image
        self.software_image = software_image
        self.limits = limits
        self.declared_params = frozenset(declared_params)
        self.runtime_class = runtime_class
        # The executor enforces the wall limit; this soft bound only catches a stuck run.
        self.timeout = timeout or limits["wall_seconds"] + 120

    def describe(self) -> dict:
        """Return what identifies this runner."""
        return {
            "driver_image": self.driver_image,
            "software_image": self.software_image,
            "limits": self.limits,
            "runtime_class": self.runtime_class,
            "scoring": self.backend.scorer.config.model_dump(mode="json"),
        }

    def run(self, candidate: Candidate, scenario_params: dict) -> TrialResult:
        """Run one trial. A candidate outside the space raises before any container starts."""
        params = {**candidate.knobs, **scenario_params}
        trial = LocalTrial(
            driver_image=self.driver_image,
            software_image=self.software_image,
            params=params,
            limits=self.limits,
            candidate_id=candidate.candidate_id,
            envelope=self.space.envelope(fixed=scenario_params),
            runtime_class=self.runtime_class,
        )
        self.backend.scorer.last = None
        try:
            result = self.backend.run(trial, timeout=self.timeout)
        except _INFRASTRUCTURE as error:
            return TrialResult("infrastructure", detail=f"{type(error).__name__}: {error}"[:300])
        return self._result(result)

    def _result(self, result: object) -> TrialResult:
        ids = {"execution_id": result.execution_id, "run_id": result.provenance["run_id"]}
        if result.status != "executed":
            return TrialResult(
                "infrastructure",
                exit_class=result.exit_class,
                detail=f"{result.status}: {result.detail}"[:300],
                **ids,
            )
        if result.exit_class != "ok":
            kind = "crashed" if result.exit_class in CRASH_CLASSES else "infrastructure"
            detail = result.detail or _driver_said(result.artifacts)
            return TrialResult(kind, exit_class=result.exit_class, detail=detail, **ids)
        recording = result.artifacts / RECORDING if result.artifacts else None
        scored = result.scores or {}
        extra = self.backend.scorer.last or {}
        return TrialResult(
            "ok",
            scores=dict(scored.get("values") or {}),
            score_status={
                name: status for name, status in extra.get("status", {}).items() if status != "ok"
            },
            exit_class="ok",
            recording=recording if recording and recording.is_file() else None,
            recording_sha256=extra.get("sha256"),
            baseline_sha256=extra.get("baseline_sha256"),
            detail=scored.get("error") or "",
            **ids,
        )


def _driver_said(artifacts: Path | None) -> str:
    """Return the failed driver's own account from its result.json, or nothing."""
    try:
        said = json.loads((artifacts / "result.json").read_bytes())
    except (TypeError, OSError, ValueError):
        return ""
    detail = said.get("detail") if isinstance(said, dict) else None
    return detail[:2048] if isinstance(detail, str) else ""


def runtime_class_for(profile: TrialProfile) -> str:
    """Return how the simulator runs: ``operator`` once the profile opts in, else ``candidate``.

    A sample's simulator image is built by us, so a profile may run it as operator software
    under ``runc`` (``runtimes.operator_sut``): the sample's fallback when it cannot keep
    real time under gVisor. Without that opt-in it is a candidate, under ``runsc``.
    """
    return "operator" if profile.operator_sut_allowed else "candidate"


def make_factory(  # noqa: PLR0913 -- everything a study needs to run trials
    profile_file: Path | str,
    space: Space,
    *,
    driver_image: str,
    software_image: str,
    config: nav_scores.NavConfig,
    wall_seconds: int,
    declared_params: Collection[str] = (),
) -> Callable[[Path], NavRunner]:
    """Return ``factory(root) -> NavRunner``, each rooted in its own local backend directory.

    ``profile_file`` is JSON with the operator's ``trials`` block, as for the local backend's
    own command line. Trial limits are the profile's ceiling, with the wall limit lowered.
    """
    profile = TrialProfile.from_config(json.loads(Path(profile_file).read_text(encoding="utf-8")))
    if profile is None:
        raise ValueError("The profile must enable trials.")
    limits = {name: profile.limits_ceiling[name] for name in contract.LIMITS}
    limits["wall_seconds"] = min(limits["wall_seconds"], wall_seconds)

    def factory(root: Path) -> NavRunner:
        backend = LocalBackend(root, profile, scorer=NavScorer(config))
        return NavRunner(
            backend,
            space,
            driver_image=driver_image,
            software_image=software_image,
            limits=limits,
            declared_params=declared_params,
            runtime_class=runtime_class_for(profile),
        )

    return factory


def load_catalogue(directory: Path | str) -> tuple[dict, dict]:
    """Read a driver image's ``trial-params.schema.json`` and ``nav-knobs.json`` from a folder."""
    directory = Path(directory)
    schema = contract.load_param_schema((directory / "trial-params.schema.json").read_bytes())
    knobs = json.loads((directory / "nav-knobs.json").read_text(encoding="utf-8"))
    return schema, knobs
