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

A ``Scorer`` runs in-process over a **private copy** of the collected outputs
(regular files only), never the collected directory itself, so it cannot change the
evidence its provenance digests. It must treat the outputs as **untrusted input**. It
runs only on a clean run: executed, exit class ``ok``, images verified, nothing
truncated. A scorer that raises or returns anything but named finite numbers is
recorded as a scoring error; the provenance record is written either way.

It refuses to start where it could interfere with a fleet worker: on a scratch mount
claimed by a fleet executor, or where an enrolled fleet identity exists. Its executor
labels every resource with its own owner label, so its recovery never touches another
executor's containers or networks.

Trial, attempt and candidate ids live only in the typed
``bagel.trial.provenance.v1`` record, never in a free-form context object.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from bagel_mcp.sink.publish.trials import contract, isolation
from bagel_mcp.sink.publish.trials.engine import Engine, EngineError
from bagel_mcp.sink.publish.trials.executor import (
    LOCAL_APPROVAL_SENTINEL,
    SCRATCH_OWNER_FILE,
    TERMINAL,
    Executor,
)
from bagel_mcp.sink.publish.trials.journal import atomic
from bagel_mcp.sink.publish.trials.profile import TrialProfile

PROVENANCE_SCHEMA = "bagel.trial.provenance.v1"
# A fixed local marker, not a real installation: the same value on every machine,
# never issued by the fleet, so no fleet record can ever match a local run.
LOCAL_INSTALLATION = "ins_" + contract.digest("bagel-local-dev")[:32]
CANDIDATE_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
SCORE_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
DEFAULT_TIMEOUT_SECONDS = 3600
# After the soft timeout cancels the trial, this much longer is allowed for the
# executor to stop, remove and collect; past it, run() preempts and returns timed_out.
HARD_GRACE_SECONDS = 120.0
# A recovery sweep owed from an unreachable engine (nothing in flight) waits this long
# for the engine, then run() fails fast with "engine unavailable".
OWED_SWEEP_SECONDS = 30.0
# While run()'s hard bound is active, every engine call gets at most the remaining
# budget, and never less than this (so cleanup after the bound still gets a try).
MIN_ENGINE_CALL_SECONDS = 1.0


class LocalRefusedError(RuntimeError):
    """LocalBackend will not start here (it would interfere with a fleet worker)."""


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
        identity_directory: Path | str | None = None,
        **executor_options: object,
    ) -> None:
        """Refuse a fleet host, then build the executor with no owner or stamping, and recover."""
        _refuse_fleet_host(profile, identity_directory)
        self.root = Path(root)
        self._until: float | None = None  # run()'s hard bound (monotonic), when active
        self.engine = self._private_engine(engine or Engine())
        self.scorer = scorer
        self._sleep = sleep
        self.executor = executor_factory(
            self.root / "executor",
            profile,
            self.engine,  # its calls inside run() respect the hard bound (_clamp_engine)
            owner=lambda: None,  # no enrollment is consulted, and none is claimed
            tenant=lambda: None,  # local-dev obligations are not tenant-bound
            stamp=lambda paths, owner: None,  # unstamped outputs can never be uploaded
            unstamp=lambda paths: None,  # nothing was stamped, so nothing to invalidate
            local_dev=True,
            **executor_options,
        )
        self.executor.recover()

    def _clamp(self, timeout: float) -> float:
        if self._until is None:
            return timeout
        return max(MIN_ENGINE_CALL_SECONDS, min(timeout, self._until - time.monotonic()))

    def _private_engine(self, engine: Engine) -> Engine:
        """Return a private engine whose calls inside run() respect its hard bound.

        Every engine operation goes through ``run`` (inspect, json and labelled call it
        internally) or ``run_limited``. The private instance is of a subclass of the
        caller's engine class that clamps those two to the remaining hard budget; it
        shares the caller's instance state, so the caller's object itself is never
        modified. Outside run() nothing is clamped.
        """
        backend, base = self, type(engine)

        def clamped(name: str) -> property:
            # A property is a data descriptor: it wins over an instance-level ``run`` in
            # the shared __dict__ (for example a monkeypatch on the caller's object),
            # whose call it then clamps too. Without one, the class method is used.
            def get(self: Engine) -> Callable[..., bytes]:
                inner = self.__dict__.get(name) or getattr(base, name).__get__(self, base)

                def call(*args: object, timeout: float = 20, **kwargs: object) -> bytes:
                    return inner(*args, timeout=backend._clamp(timeout), **kwargs)

                return call

            return property(get)

        class _Clamped(base):  # type: ignore[misc, valid-type]
            run = clamped("run")
            run_limited = clamped("run_limited")

        private = object.__new__(_Clamped)
        private.__dict__ = engine.__dict__  # shared state; the caller's object is unchanged
        return private

    def obligation(self, trial: LocalTrial, deadline: float | None = None) -> dict:
        """Build the synthetic obligation the executor validates like any other."""
        schema_digest = self._driver_schema_digest(trial, deadline)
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

    def _driver_schema_digest(self, trial: LocalTrial, deadline: float | None = None) -> str:
        """Pull the pinned driver and read its parameter schema (the executor re-checks it).

        The same registry policy and platform as the executor, inside the run's timeout.
        """
        self.executor.profile.check_images(
            {"driver_image": trial.driver_image, "software_image": trial.software_image}
        )
        platform = isolation.preflight(self.engine).platform
        remaining = 900.0 if deadline is None else max(1.0, deadline - time.monotonic())
        driver_image = trial.driver_image
        self.engine.run(
            ["pull", "--quiet", "--platform", platform, driver_image],
            timeout=min(900.0, remaining),
        )
        image_id = isolation.verify_image(self.engine.inspect("image", driver_image), driver_image)
        probe = "exe_" + uuid.uuid4().hex
        schema = self.executor.read_schema(probe, image_id)
        return "sha256:" + contract.digest(schema)

    def run(
        self,
        trial: LocalTrial,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        hard_grace: float = HARD_GRACE_SECONDS,
    ) -> LocalResult:
        """Run one trial to completion and return its result, provenance and scores.

        ``timeout`` cancels the trial once; ``timeout + hard_grace`` is a hard bound
        (for example with the engine down): run() preempts and returns ``timed_out``.
        Any exit before a terminal state (Ctrl-C included) preempts the attempt, so no
        sandbox is left running.
        """
        deadline = time.monotonic() + timeout
        hard = deadline + hard_grace
        execution_id = "exe_" + uuid.uuid4().hex
        timed_out = False
        self._until = hard  # clamp every engine call, the final preempt included
        try:
            # A previous session may have left a recovered attempt to finish first, or a
            # recovery sweep owed from an unreachable engine (even with an empty journal).
            owed_until = time.monotonic() + OWED_SWEEP_SECONDS
            while self.executor.in_flight() or self.executor.state.get("recovery_unswept"):
                now = time.monotonic()
                if not self.executor.in_flight() and now > owed_until:
                    raise EngineError(
                        "The container engine is unavailable: the recovery sweep this "
                        "backend owes could not run. Start Docker and try again."
                    )
                if now > hard:
                    raise TimeoutError("A recovered local trial did not finish in time.")
                self.executor.tick()
                self._sleep(0.5)
            self.executor.submit(self.obligation(trial, deadline), execution_id)
            cancelled = False
            while self.executor.attempt(execution_id)["phase"] not in TERMINAL:
                now = time.monotonic()
                if now > hard:
                    timed_out = True
                    break
                if now > deadline and not cancelled:
                    self.executor.cancel(execution_id, "cancelled")  # once
                    cancelled = True
                self.executor.tick()
                self._sleep(0.5)
        finally:
            try:
                if self.executor.in_flight():
                    # Whatever is in flight, the new trial or one recovered from an
                    # earlier session: never leave a sandbox running (Ctrl-C, errors).
                    self.executor.preempt("cancelled")
            finally:
                self._until = None  # even if preempt() raises: nothing stays clamped
        attempt = self.executor.attempt(execution_id)
        result = attempt.get("result") or {}
        artifacts = self.executor.root / "executions" / execution_id / "artifacts"
        provenance = provenance_record(trial, execution_id, attempt)
        if timed_out:
            # The preempted attempt may still be mid-cleanup (e.g. stopping): the run's
            # outcome is the hard timeout, in the record exactly as in the result.
            provenance = {**provenance, "status": "timed_out", "exit_class": None}
            validate_provenance(provenance)
        scores = None
        if self.scorer is not None and _clean(result) and not timed_out:
            scores = self._score(artifacts, result)
        records = self.root / "records"
        records.mkdir(parents=True, exist_ok=True)
        atomic(records / f"{execution_id}.json", {"provenance": provenance, "scores": scores})
        return LocalResult(
            status="timed_out" if timed_out else (result.get("status") or attempt["phase"]),
            exit_class=None if timed_out else result.get("exit_class"),
            execution_id=execution_id,
            artifacts=artifacts if artifacts.exists() else None,
            provenance=provenance,
            scores=scores,
            detail="hard timeout: preempted" if timed_out else str(result.get("detail") or ""),
        )

    def _score(self, artifacts: Path, result: dict) -> dict:
        """Score a private copy; a failing scorer is recorded, never fatal to the record."""
        name = getattr(self.scorer, "name", type(self.scorer).__name__)
        with tempfile.TemporaryDirectory(dir=self.root) as scratch:
            copy_dir = Path(scratch) / "artifacts"
            shutil.copytree(artifacts, copy_dir)
            try:
                values = self.scorer.score(copy_dir, copy.deepcopy(result))
                if not isinstance(values, dict):
                    raise TypeError("A scorer returns a dict of named scores.")
                for key, value in values.items():
                    if not (isinstance(key, str) and SCORE_NAME.fullmatch(key)) or not _finite(
                        value
                    ):
                        raise ValueError("Scores must be named finite numbers.")
            except Exception as exc:  # the scorer is developer code; keep the record
                return {
                    "scorer": name,
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                    "score_of_record": False,
                }
        return {"scorer": name, "values": values, "score_of_record": False}


def _finite(value: object) -> bool:
    """Return whether ``value`` is a finite int or float (1.0 and 1e-8 included), not a bool."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _refuse_fleet_host(profile: TrialProfile, identity_directory: Path | str | None) -> None:
    """Refuse a scratch mount a fleet executor claimed, or a host with an enrolled identity."""
    marker = Path(profile.scratch_mount) / SCRATCH_OWNER_FILE
    try:
        claimed = json.loads(marker.read_text()).get("mode") == "fleet"
    except (OSError, ValueError, AttributeError):
        claimed = marker.exists()
    if claimed:
        raise LocalRefusedError(
            f"The trial scratch mount {profile.scratch_mount} is used by the fleet trial "
            f"worker; LocalBackend will not share it. Use a separate scratch mount, or "
            f"remove {marker} if that worker is gone."
        )
    if identity_directory is None:
        from bagel_mcp.settings import settings

        identity_directory = settings.FLEET_IDENTITY_DIRECTORY
    given = Path(identity_directory)
    # The fleet worker's --identity names a file (identity.yaml); FLEET_IDENTITY_DIRECTORY
    # names its directory. Accept either form.
    enrolled = (
        given if given.name == "identity.yaml" or given.is_file() else given / "identity.yaml"
    )
    if enrolled.exists():
        raise LocalRefusedError(
            f"This host has an enrolled fleet identity ({identity_directory}); "
            f"LocalBackend runs only on development machines that are not enrolled."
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
    parser.add_argument(
        "--identity",
        help="a fleet identity to refuse: the robot worker's --identity file, or its "
        "directory (default: FLEET_IDENTITY_DIRECTORY)",
    )
    args = parser.parse_args()
    profile = TrialProfile.from_config(json.loads(Path(args.config).read_text()))
    if profile is None:
        parser.error("The config must enable trials.")
    trial = LocalTrial(**json.loads(Path(args.trial).read_text()))
    try:
        result = LocalBackend(args.state, profile, identity_directory=args.identity).run(trial)
    except LocalRefusedError as exc:
        parser.exit(2, f"refused: {exc}\n")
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
