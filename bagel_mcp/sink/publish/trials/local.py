"""LocalBackend: a developer simulator adapter over the isolated trial executor.

It runs one trial on the developer's own machine through **the same executor and
the same isolation** as a robot: a pinned runsc sandbox for the software under
test, the field-by-field inspect check, no egress, loop-mounted scratch, capture
exclusion, and owned-output collection. It refuses whenever isolation cannot be
verified, exactly as the executor does.

It has **no fleet or hardware authority**, and that is enforced by construction,
not by the absence of an enrollment file:

- it never claims, reports, uploads or contacts any service; this module imports
  no fleet transport, identity, upload or evaluator code;
- outputs are not ownership-stamped, so fleet upload quarantines them;
- the synthetic obligation is ``origin: sim`` and marked local in its approval
  digest; provenance uses a ``local:`` run id and ``origin: local-dev``;
- scores are produced only for the developer and are never a score of record;
- the synthetic obligation carries the fixed ``LOCAL_APPROVAL_SENTINEL`` approval
  digest, which a fleet executor refuses outright.

A ``Scorer`` runs in-process over outputs derived from the candidate (copies, mode
0400, regular files only). It must treat them as **untrusted input**. It runs only on
a clean run: executed, exit class ``ok``, images verified, nothing truncated.

Trial, attempt and candidate ids live only in the typed
``bagel.trial.provenance.v1`` record, never in a free-form context object.
"""

from __future__ import annotations

import argparse
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from bagel_mcp.sink.publish.trials import contract, isolation
from bagel_mcp.sink.publish.trials.engine import Engine
from bagel_mcp.sink.publish.trials.executor import LOCAL_APPROVAL_SENTINEL, TERMINAL, Executor
from bagel_mcp.sink.publish.trials.journal import atomic
from bagel_mcp.sink.publish.trials.profile import TrialProfile

PROVENANCE_SCHEMA = "bagel.trial.provenance.v1"
LOCAL_INSTALLATION = "ins_" + contract.digest("bagel-local-dev")[:32]
CANDIDATE_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
SCORE_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
DEFAULT_TIMEOUT_SECONDS = 3600


class Scorer(Protocol):
    """Score a finished trial's collected outputs (developer feedback only)."""

    name: str

    def score(self, artifacts: Path, manifest: dict) -> dict[str, float]:
        """Return named finite scores for the collected outputs."""


@dataclass(frozen=True)
class LocalTrial:
    """One local trial request. Ids are typed and land only in provenance."""

    driver_image: str
    software_image: str
    params: dict
    limits: dict
    candidate_id: str
    trial_id: str = field(default_factory=lambda: "trl_" + uuid.uuid4().hex)
    attempt: int = 1
    runtime_class: str = "candidate"
    envelope: dict | None = None
    offline_grace_seconds: int = contract.DEFAULT_OFFLINE_GRACE_SECONDS

    def __post_init__(self) -> None:
        """Validate the typed ids up front."""
        if not CANDIDATE_ID.fullmatch(self.candidate_id or ""):
            raise ValueError("candidate_id must be a short lowercase identifier.")
        if not contract.TARGET_ID.fullmatch(self.trial_id):
            raise ValueError("trial_id must be trl_ followed by 32 lowercase hex.")


@dataclass(frozen=True)
class LocalResult:
    """What a local run produced."""

    status: str
    exit_class: str | None
    execution_id: str
    artifacts: Path | None
    provenance: dict
    scores: dict | None
    detail: str = ""


def provenance_record(trial: LocalTrial, execution_id: str, attempt: dict) -> dict:
    """Build the closed, typed ``bagel.trial.provenance.v1`` record for a local run."""
    result = attempt.get("result") or {}
    identity = {
        "obligation_digest": attempt.get("obligation_digest"),
        "execution_id": execution_id,
    }
    record = {
        "schema": PROVENANCE_SCHEMA,
        "run_id": "local:" + contract.digest(identity)[:32],
        "origin": "local-dev",
        "trial_id": trial.trial_id,
        "attempt": trial.attempt,
        "candidate_id": trial.candidate_id,
        "execution_id": execution_id,
        "obligation_digest": attempt.get("obligation_digest"),
        "isolation_profile_digest": result.get("isolation_profile_digest"),
        "driver_image": trial.driver_image,
        "software_image": trial.software_image,
        "param_schema_digest": attempt.get("obligation", {}).get("param_schema_digest"),
        "runtimes": {
            role: info.get("name") for role, info in (result.get("runtimes") or {}).items()
        },
        "status": result.get("status") or attempt.get("phase"),
        "exit_class": result.get("exit_class"),
        "outputs_digest": contract.digest(result.get("files") or []),
        "score_of_record": False,
    }
    validate_provenance(record)
    return record


PROVENANCE_KEYS = (
    "schema",
    "run_id",
    "origin",
    "trial_id",
    "attempt",
    "candidate_id",
    "execution_id",
    "obligation_digest",
    "isolation_profile_digest",
    "driver_image",
    "software_image",
    "param_schema_digest",
    "runtimes",
    "status",
    "exit_class",
    "outputs_digest",
    "score_of_record",
)


def validate_provenance(record: dict) -> None:
    """Refuse anything but the closed typed record (no free-form context)."""
    if not isinstance(record, dict) or set(record) != set(PROVENANCE_KEYS):
        raise ValueError("Trial provenance has exactly the documented fields.")
    if record["schema"] != PROVENANCE_SCHEMA or record["origin"] != "local-dev":
        raise ValueError("Unsupported provenance schema or origin.")
    if not re.fullmatch(r"local:[0-9a-f]{32}", record["run_id"]):
        raise ValueError("Local provenance uses a local: run id.")
    if not contract.TARGET_ID.fullmatch(record["trial_id"]):
        raise ValueError("trial_id is malformed.")
    if not re.fullmatch(r"exe_[0-9a-f]{32}", record["execution_id"]):
        raise ValueError("execution_id is malformed.")
    if not CANDIDATE_ID.fullmatch(record["candidate_id"]):
        raise ValueError("candidate_id is malformed.")
    if record["score_of_record"] is not False:
        raise ValueError("A local run is never a score of record.")


class LocalBackend:
    """Run local simulator trials through the isolated executor, with no fleet authority."""

    def __init__(  # noqa: PLR0913 -- collaborators are injected for tests
        self,
        root: Path | str,
        profile: TrialProfile,
        engine: Engine | None = None,
        *,
        scorer: Scorer | None = None,
        sleep: Callable[[float], None] = time.sleep,
        executor_factory: Callable[..., Executor] = Executor,
        **executor_options: object,
    ) -> None:
        """Build the executor with no owner and no stamping, and recover it."""
        self.root = Path(root)
        self.engine = engine or Engine()
        self.scorer = scorer
        self._sleep = sleep
        self.executor = executor_factory(
            self.root / "executor",
            profile,
            self.engine,
            owner=lambda: None,  # no enrollment is consulted, and none is claimed
            tenant=lambda: None,  # local-dev obligations are not tenant-bound
            stamp=lambda paths, owner: None,  # unstamped outputs can never be uploaded
            local_dev=True,
            **executor_options,
        )
        self.executor.recover()

    def obligation(self, trial: LocalTrial) -> dict:
        """Build the synthetic obligation the executor validates like any other."""
        schema_digest = self._driver_schema_digest(trial.driver_image)
        now = datetime.now(timezone.utc)
        body = {
            "schema": contract.BODY_SCHEMA,
            "target_id": trial.trial_id,
            "attempt": trial.attempt,
            "installation_id": LOCAL_INSTALLATION,
            "credential_generation": 1,
            "revision": 1,
            "origin": "sim",
            "runtime_class": trial.runtime_class,
            "isolation_profile_digest": self.executor.isolation_profile_digest(trial.runtime_class),
            "capture_compatible": False,
            "driver_image": trial.driver_image,
            "software_image": trial.software_image,
            "param_schema_digest": schema_digest,
            "params": trial.params,
            "envelope": trial.envelope,
            "limits": trial.limits,
            "offline_grace_seconds": trial.offline_grace_seconds,
            "expires_at": (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000000+00:00"),
            "approval_digest": LOCAL_APPROVAL_SENTINEL,
            "cancel": False,
        }
        return contract.validate_obligation(body)

    def _driver_schema_digest(self, driver_image: str) -> str:
        """Pull the pinned driver and read its parameter schema (the executor re-checks it)."""
        self.engine.run(["pull", "--quiet", driver_image], timeout=900)
        image_id = isolation.verify_image(self.engine.inspect("image", driver_image), driver_image)
        probe = "exe_" + uuid.uuid4().hex
        schema = self.executor.read_schema(probe, image_id)
        return "sha256:" + contract.digest(schema)

    def run(self, trial: LocalTrial, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> LocalResult:
        """Run one trial to completion and return its result, provenance and scores."""
        execution_id = "exe_" + uuid.uuid4().hex
        self.executor.submit(self.obligation(trial), execution_id)
        deadline = time.monotonic() + timeout
        while self.executor.attempt(execution_id)["phase"] not in TERMINAL:
            if time.monotonic() > deadline:
                self.executor.cancel(execution_id, "cancelled")
            self.executor.tick()
            self._sleep(0.5)
        attempt = self.executor.attempt(execution_id)
        result = attempt.get("result") or {}
        artifacts = self.executor.root / "executions" / execution_id / "artifacts"
        provenance = provenance_record(trial, execution_id, attempt)
        scores = None
        if self.scorer is not None and _clean(result):
            values = self.scorer.score(artifacts, result)
            for name, value in values.items():
                if not SCORE_NAME.fullmatch(name) or not contract._number(value):
                    raise ValueError("Scores must be named finite numbers.")
            scores = {"scorer": self.scorer.name, "values": values, "score_of_record": False}
        records = self.root / "records"
        records.mkdir(parents=True, exist_ok=True)
        atomic(records / f"{execution_id}.json", {"provenance": provenance, "scores": scores})
        return LocalResult(
            status=result.get("status") or attempt["phase"],
            exit_class=result.get("exit_class"),
            execution_id=execution_id,
            artifacts=artifacts if artifacts.exists() else None,
            provenance=provenance,
            scores=scores,
            detail=str(result.get("detail") or ""),
        )


def _clean(result: dict) -> bool:
    """Score only a complete, verified, untruncated run that ended normally."""
    return (
        result.get("status") == "executed"
        and result.get("exit_class") == "ok"
        and result.get("image_verified") is True
        and result.get("truncated") is False
        and result.get("partial") is False
    )


def main() -> None:
    """Run one local trial: ``python -m bagel_mcp.sink.publish.trials.local``."""
    parser = argparse.ArgumentParser(description="Run one isolated simulator trial locally.")
    parser.add_argument("--config", required=True, help="JSON with a 'trials' profile block")
    parser.add_argument("--trial", required=True, help="JSON LocalTrial fields")
    parser.add_argument("--state", required=True, help="local state directory")
    args = parser.parse_args()
    profile = TrialProfile.from_config(json.loads(Path(args.config).read_text()))
    if profile is None:
        parser.error("The config must enable trials.")
    trial = LocalTrial(**json.loads(Path(args.trial).read_text()))
    result = LocalBackend(args.state, profile).run(trial)
    print(  # noqa: T201 -- CLI output
        json.dumps(
            {
                "status": result.status,
                "exit_class": result.exit_class,
                "execution_id": result.execution_id,
                "artifacts": str(result.artifacts) if result.artifacts else None,
                "provenance": result.provenance,
                "detail": result.detail,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
