"""Detached, journaled trial executor for the application worker.

The worker loop is synchronous, so a trial never runs inline: ``tick()`` advances
each attempt by one bounded step and returns. Slow work (image pulls, the trial
itself, container removal, output collection) runs detached and is observed on
later ticks. Every phase change is journaled before its effect.

Phases (v3 names in brackets; claim and admission arrive with the fleet claim)::

    seen -> pulling -> pulled -> verified [isolation_verified] -> running
         -> stopping -> removing -> stopped -> collecting
    terminal: executed | cancelled | rejected | interrupted

Application delivery always wins: ``preempt()`` stops any in-flight trial before
an application install or rollback, and nothing here holds application jobs.

This module has no server admission and makes no cloud calls. ``submit`` takes an
already-authorized obligation; wiring it to the fleet claim is a later change.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import io
import logging
import os
import re
import shutil
import tarfile
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from bagel_mcp.sink.publish.trials import contract, isolation, pids, scratch
from bagel_mcp.sink.publish.trials.collect import collect
from bagel_mcp.sink.publish.trials.engine import Engine, EngineError
from bagel_mcp.sink.publish.trials.isolation import IsolationError
from bagel_mcp.sink.publish.trials.journal import atomic, load
from bagel_mcp.sink.publish.trials.profile import TrialProfile

log = logging.getLogger("fleet-trials")

EXECUTION_ID = re.compile(r"exe_[0-9a-f]{32}")
# The fixed approval_digest of developer-local obligations (LocalBackend): the sha256 of
# "bagel-local-dev". A fleet executor refuses it; a local executor accepts only it.
LOCAL_APPROVAL_SENTINEL = "sha256:" + hashlib.sha256(b"bagel-local-dev").hexdigest()
TERMINAL = ("executed", "cancelled", "rejected", "interrupted")
STARTED = ("running", "stopping", "removing", "stopped", "collecting")
SCHEMA_PATH = "/bagel/trial-params.schema.json"
TAR_OVERHEAD = 4096
PULL_TIMEOUT_SECONDS = 900
REMOVE_TIMEOUT_SECONDS = 60
COLLECT_TIMEOUT_SECONDS = 300
COLLECT_ATTEMPTS = 3
# The timer's look at the containers before it kills them is bounded per container,
# so a hung engine delays the kill by at most this (the kill itself is engine-bounded).
DEADLINE_INSPECT_SECONDS = 2.0
# Past the collection deadline, a commit still holding its lock (rename, stamps,
# manifest hung on storage) gets this long before the attempt ends commit_timeout.
COMMIT_GRACE_SECONDS = 60
# A published collection's scratch may already be gone: a failed re-stamp rolls back
# evidence that cannot be collected again, so it is retried after these pauses first.
RESTAMP_BACKOFF_SECONDS = (0.5, 2.0)
# How often an idle tick retries a discard that _end() skipped on an unreadable manifest.
DISCARD_RETRY_SECONDS = 60
CGROUP_ATTACH_SECONDS = 2.0
MIN_TMPFS_BYTES = 2**20  # tmpfs size 0 would mean "unbounded" to the engine
# Our own decisions outrank what the containers did; resource limits outrank exits.
DECIDED = ("isolation_violation", "pids_unmonitored", "preempted", "capture_active")
CANCELLED_CLASSES = (*DECIDED, "cancelled")
# Stopped because something failed, not because anyone decided to: these end
# ``interrupted`` with the failure attached, never ``cancelled``.
FAILED_CLASSES = ("engine_error", "executor_error")
ENGINE_BACKOFF_START = 1.0  # seconds before the first retry once the engine fails
ENGINE_BACKOFF_MAX = 60.0  # doubling stops here
SIZE_WALK_ENTRIES = 200_000  # bound on measuring a retained scratch directory once
ENGINE_PHASES = ("running", "stopping", "removing")  # steps that call the engine
# A fleet executor claims its scratch mount with this file; LocalBackend refuses a
# claimed mount rather than share it.
SCRATCH_OWNER_FILE = ".bagel-trials-owner.json"


class Executor:
    """Run at most one isolated trial at a time, one bounded step per tick."""

    def __init__(  # noqa: PLR0913 -- collaborators are injected for tests
        self,
        root: Path | str,
        profile: TrialProfile,
        engine: Engine | None = None,
        *,
        owner: Callable[[], dict | None] | None = None,
        tenant: Callable[[], str | None] | None = None,
        stamp: Callable[[list[Path], dict | None], None] | None = None,
        unstamp: Callable[[list[Path]], None] | None = None,
        chown: Callable[[str, int, int], None] = os.chown,
        clock: Callable[[], float] = time.monotonic,
        verify_scratch: Callable[..., None] = scratch.verify,
        protected: tuple[Path, ...] = (),
        identity_directory: Path | None = None,
        local_dev: bool = False,
    ) -> None:
        """Load the journal; call ``recover()`` before the first tick."""
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "journal.json"
        self.profile = profile
        self.engine = engine or Engine()
        # The identity the worker was actually given (its --identity), never a default.
        self._owner = owner or functools.partial(_current_owner, identity_directory)
        self._tenant = tenant or functools.partial(_enrolled_tenant, identity_directory)
        self._stamp = stamp or _stamp_outputs
        # Invalidation deletes ownership records; it never reads (hashes) the files.
        self._unstamp = unstamp or _unstamp_outputs
        self._chown = chown
        self._clock = clock
        self._verify_scratch = verify_scratch
        self._protected = (self.root, *protected)
        self._local_dev = local_dev
        # Labels every resource this executor creates; recovery touches only these.
        # The fleet executor's namespace is a constant: moving its --state root never
        # strands labelled resources. LocalBackend's is a digest of its own root.
        self.namespace = (
            "local-" + contract.digest(str(self.root.resolve()))[:16] if local_dev else "fleet"
        )
        self._pulls: dict[str, tuple[list, float]] = {}
        self._removals: dict[str, tuple[list, float]] = {}
        self._collections: dict[str, tuple[threading.Thread, dict, float]] = {}
        self._deadlines: dict[str, float] = {}
        self._timers: dict[str, threading.Timer] = {}
        # execution id -> roles that had already exited when the deadline timer fired
        self._deadline_fired: dict[str, set[str]] = {}
        self._deferred: set[str] = set()  # attempts whose decision was deferred once
        self._watches: dict[str, dict[str, pids.PidsWatch]] = {}
        self._backoff: dict[str, tuple[float, float]] = {}  # id -> (delay, next try)
        self.engine_unavailable: dict | None = None  # since when, and why
        self._probe = (ENGINE_BACKOFF_START / 2, 0.0)  # (delay, next try) when no step retries
        self._discard_retry_at = 0.0  # next idle retry of an owed discard
        self.state = (
            load(self.path) if self.path.exists() else {"attempts": {}, "recovery_blocked": False}
        )

    # --- journal ------------------------------------------------------------------------------

    def save(self) -> None:
        """Journal before every effect."""
        atomic(self.path, self.state)

    def attempt(self, execution_id: str) -> dict:
        """Return one journaled attempt."""
        return self.state["attempts"][execution_id]

    def in_flight(self) -> bool:
        """Whether any attempt has not reached a terminal phase."""
        return any(a["phase"] not in TERMINAL for a in self.state["attempts"].values())

    def status(self) -> dict:
        """Return what the worker's next status report carries about trials.

        ``engine_unavailable`` says why trials are blocked; ``retained_scratch`` lists
        interrupted attempts whose scratch is kept as evidence, so the cloud can show
        that operator cleanup is needed (removing the directory is the only way to
        free it).
        """
        try:
            retained = self._retained_scratch()
        except Exception as exc:  # status is reported, never allowed to fail the worker
            log.warning("Trial status incomplete: %s", type(exc).__name__)
            retained = []
        return {
            "accepting": self.accepting(),
            "recovery_blocked": self.state["recovery_blocked"],
            "engine_unavailable": self.engine_unavailable,
            "in_flight": [
                i for i, a in self.state["attempts"].items() if a["phase"] not in TERMINAL
            ],
            "retained_scratch": retained,
            "retained_scratch_bytes": sum(r["bytes"] for r in retained),
        }

    def _retained_scratch(self) -> list[dict]:
        """Retained scratch still on disk, from sizes recorded once when it was retained."""
        return [
            {"execution_id": i, "bytes": a.get("retained_scratch_bytes", 0)}
            for i, a in self.state["attempts"].items()
            if a["phase"] in TERMINAL
            and (a.get("result") or {}).get("scratch_retained")
            and _present(self._scratch(i))
        ]

    def accepting(self) -> bool:
        """Whether a new trial may be accepted (recovery problems block only new trials)."""
        return (
            not self.state["recovery_blocked"]
            and not self.in_flight()
            and self.engine_unavailable is None
        )

    # --- admission (supplied by the caller in this release) ----------------------------------

    def submit(self, obligation: dict, execution_id: str, run_seconds: int | None = None) -> None:
        """Accept an already-authorized obligation for local execution."""
        if not isinstance(execution_id, str) or not EXECUTION_ID.fullmatch(execution_id):
            raise ValueError("execution_id must be exe_ followed by 32 lowercase hex.")
        if not self.accepting():
            raise ValueError("Another trial is in flight or recovery is blocked.")
        if execution_id in self.state["attempts"]:
            raise ValueError("This execution was already accepted; a retry is a new execution.")
        if self._local_dev:
            # Developer-local runs carry the fixed sentinel instead of a fleet approval.
            obligation = contract.validate_obligation(obligation)
            if obligation["approval_digest"] != LOCAL_APPROVAL_SENTINEL:
                raise ValueError("A local executor runs only local-dev obligations.")
        else:
            if obligation.get("approval_digest") == LOCAL_APPROVAL_SENTINEL:
                raise ValueError("A local-dev obligation is never admitted from the fleet.")
            tenant = self._tenant()  # from this robot's enrolled identity, never the obligation
            if not tenant:
                raise ValueError("This robot has no enrolled tenant; trials need an identity.")
            obligation = contract.validate_bound(obligation, tenant)
        contract.check_local_params(obligation["params"])
        if obligation["cancel"]:
            raise ValueError("The obligation is cancelled.")
        self.state["attempts"][execution_id] = {
            "phase": "seen",
            "obligation": obligation,
            "obligation_digest": contract.digest(obligation),
            "run_seconds": run_seconds,
            "cancel": None,
        }
        self.save()

    def cancel(self, execution_id: str, reason: str = "cancelled") -> None:
        """Request a stop; it takes effect on the next tick."""
        attempt = self.attempt(execution_id)
        if attempt["phase"] not in TERMINAL and not attempt.get("cancel"):
            attempt["cancel"] = reason
            self.save()

    def preempt(self, reason: str = "preempted") -> None:
        """Stop every in-flight trial now, for an application install or rollback.

        Never raises: application delivery must proceed whatever happens here.
        Containers are force-removed immediately; collection continues on later ticks.
        """
        for execution_id, attempt in list(self.state["attempts"].items()):
            if attempt["phase"] in TERMINAL:
                continue
            try:
                log.warning("Trial %s preempted by application delivery.", execution_id)
                attempt["cancel"] = attempt.get("cancel") or reason
                if attempt["phase"] not in STARTED:
                    self._cancel_before_start(execution_id, attempt)
                    continue
                self._finish_watches(execution_id, attempt)
                attempt.setdefault("exit_class", reason)
                attempt["exit_class"] = classify(attempt)  # pids/oom events still count
                for process in self._removals.pop(execution_id, ([], 0.0))[0]:
                    process.kill()
                self._force_remove(execution_id)
                if attempt["phase"] in ("running", "stopping", "removing"):
                    # Removed now; the removing step re-checks survivors before collection.
                    attempt["phase"] = "removing"
                self.save()
            except Exception as exc:
                log.warning("Trial preemption incomplete: %s", type(exc).__name__)

    # --- the per-tick state machine ----------------------------------------------------------

    def tick(self) -> None:
        """Advance every in-flight attempt by one bounded step."""
        for execution_id, attempt in list(self.state["attempts"].items()):
            if attempt["phase"] in TERMINAL:
                continue
            _, next_try = self._backoff.get(execution_id, (0.0, 0.0))
            if self._clock() < next_try:
                continue  # the engine was unavailable: wait out the backoff
            step = getattr(self, "_step_" + attempt["phase"])
            phase = attempt["phase"]
            try:
                reached_engine = step(execution_id, attempt) is not False
            except EngineError as exc:
                if phase in STARTED:
                    self._engine_down(execution_id, attempt, exc)
                else:
                    self._fail(execution_id, attempt, exc)
            except (IsolationError, ValueError, OSError) as exc:
                self._fail(execution_id, attempt, exc)
            else:
                if phase in ENGINE_PHASES and reached_engine:  # a real engine call succeeded
                    self._engine_up(execution_id)
        unswept = self.state.get("recovery_unswept") and not self.in_flight()
        if not self._backoff and (self.engine_unavailable is not None or unswept):
            # Nothing else will try the engine (e.g. it was down at startup), or the
            # sweep recover() could not run is still owed once nothing is in flight.
            self._probe_engine()
        self._retry_owed_discards()

    def _retry_owed_discards(self) -> None:
        """Retry, while idle, the discards _end() skipped on an unreadable manifest."""
        if self.in_flight() or self._clock() < self._discard_retry_at:
            return
        self._discard_retry_at = self._clock() + DISCARD_RETRY_SECONDS
        for execution_id, attempt in self.state["attempts"].items():
            if attempt["phase"] in TERMINAL and attempt.get("discard_pending"):
                try:
                    retried = self._retry_discard(execution_id, attempt)
                except OSError as exc:  # still owed; the next idle retry tries again
                    log.warning("Trial %s discard not finished: %s", execution_id, exc)
                    continue
                if retried:
                    self.save()

    def _engine_down(self, execution_id: str, attempt: dict, exc: Exception) -> None:
        """Retry a started attempt's step with backoff; this blocks only new trials."""
        delay, _ = self._backoff.get(execution_id, (ENGINE_BACKOFF_START / 2, 0.0))
        delay = min(delay * 2, ENGINE_BACKOFF_MAX)
        self._backoff[execution_id] = (delay, self._clock() + delay)
        if self.engine_unavailable is None:  # one line per state change, not per tick
            log.warning("Container engine unavailable; trials blocked, retrying: %s", exc)
            self.engine_unavailable = {"since": _utcnow(), "detail": str(exc)[:300]}
        if attempt["phase"] == "running" or not attempt.get("failure"):
            self._fail(execution_id, attempt, exc, quiet=True)

    def _engine_up(self, execution_id: str) -> None:
        self._backoff.pop(execution_id, None)
        if self.engine_unavailable is not None and not self._backoff:
            self._engine_available()

    def _engine_available(self) -> None:
        log.warning("Container engine available again; trials unblocked.")
        self.engine_unavailable = None
        self._probe = (ENGINE_BACKOFF_START / 2, 0.0)

    def _probe_engine(self) -> None:
        """Try the engine with the same backoff; on success, finish what recovery could not.

        Clears ``engine_unavailable`` on the first successful engine call, so it is never
        restart-required. If recover() could not reach the engine (journaled as
        ``recovery_unswept``) and nothing is in flight, the orphan sweep it owed runs now
        and decides ``recovery_blocked`` again, whether or not ``engine_unavailable`` is
        still set (a recovered attempt's own step may have cleared that first).
        """
        delay, next_try = self._probe
        if self._clock() < next_try:
            return
        try:
            if self.state.get("recovery_unswept") and not self.in_flight():
                self.state["recovery_blocked"] = self._sweep()
                self.state["recovery_unswept"] = False
                self.save()
            else:
                self.engine.labelled("container", isolation.LABEL)
        except (EngineError, OSError):
            delay = min(delay * 2, ENGINE_BACKOFF_MAX)
            self._probe = (delay, self._clock() + delay)
            return
        if self.engine_unavailable is not None:
            self._engine_available()
        else:
            self._probe = (ENGINE_BACKOFF_START / 2, 0.0)

    def _fail(
        self, execution_id: str, attempt: dict, exc: Exception, *, quiet: bool = False
    ) -> None:
        reason = "isolation_unverified" if isinstance(exc, IsolationError) else "rejected"
        if not quiet:
            log.warning("Trial %s %s: %s", execution_id, reason, exc)
        if attempt["phase"] in STARTED:
            # Never leave a started attempt behind: stop it and keep its evidence.
            attempt["failure"] = {"reason": reason, "detail": str(exc)[:500]}
            if attempt["phase"] == "running":
                if reason == "isolation_unverified":
                    exit_class = "isolation_violation"
                elif isinstance(exc, EngineError):
                    exit_class = "engine_error"
                else:
                    exit_class = "executor_error"
                self._stop(attempt, exit_class)
            self.save()
            return
        self._cleanup_before_start(execution_id)
        self._end(attempt, "rejected", {"reason": reason, "detail": str(exc)[:500]})

    def _end(self, attempt: dict, status: str, result: dict) -> None:
        """Record a terminal state. A recorded cancel request wins over any other ending.

        The single exit point also enforces one invariant: unless the result references
        a published manifest as its outputs, whatever is under artifacts/ is discarded
        (stamps invalidated by deleting their records, never by hashing) before the end
        is journaled. No terminal attempt can leave a valid owner stamp it does not
        report.
        """
        execution_id = next(i for i, a in self.state["attempts"].items() if a is attempt)
        if "files" not in result and result.get("reason") != "commit_timeout":
            # commit_timeout means storage is hung: no I/O on it from the tick thread.
            # The collector rolls its writes back itself once the fence refuses its
            # commit, and recover() discards them if the worker dies first. An
            # unavailable manifest is never treated as unpublished: the discard is
            # journaled as owed and recover() retries it once the manifest reads.
            if self._discardable(execution_id):
                self._discard_artifacts(execution_id)
            else:
                attempt["discard_pending"] = True
        # The deadline timer stays armed through stopping and removing; it may have
        # fired after the attempt left running. Nothing reads the flag after this.
        if result.get("reason") != "removal_failed":
            self._cancel_timer(execution_id)  # a normal end: nothing left to kill
        # After removal_failed a live survivor keeps its deadline kill (the timer stays
        # armed; _deadline_kill records nothing for an attempt that already ended).
        self._deadline_fired.pop(execution_id, None)
        self._deferred.discard(execution_id)
        if result.get("scratch_retained") and not _present(self._scratch(execution_id)):
            result = {**result, "scratch_retained": False}  # e.g. removed after a commit
        if result.get("scratch_retained") and "retained_scratch_bytes" not in attempt:
            # Measured once, here; admission only sums the recorded sizes.
            attempt["retained_scratch_bytes"] = _tree_bytes(self._scratch(execution_id))
        cancel = attempt.get("cancel")
        if cancel and status != "cancelled":
            result = {**result, "ended_as": status, "cancel_reason": cancel}
            status = "cancelled"
        attempt["phase"] = status
        attempt["result"] = {"status": status, **result}
        self.save()

    def _cleanup_before_start(self, execution_id: str) -> None:
        """Kill pulls, remove anything created, drop the scratch directory."""
        for pull in self._pulls.pop(execution_id, ([], 0.0))[0]:
            pull.kill()
        try:
            self._force_remove(execution_id)
        except (EngineError, OSError):
            self.state["recovery_blocked"] = True
        shutil.rmtree(self._scratch(execution_id), ignore_errors=True)

    def _cancel_before_start(self, execution_id: str, attempt: dict) -> None:
        """End a cancellation before any code ran as ``cancelled`` (never rejected), cleaned up."""
        self._cleanup_before_start(execution_id)
        self._end(attempt, "cancelled", {"reason": attempt["cancel"]})

    def _scratch_full(self, execution_id: str, attempt: dict) -> bool:
        """Refuse to start when retained scratch leaves no room for this trial's outputs.

        Cheap: a sum of sizes recorded when scratch was retained, and one statvfs. The
        configured size stays a hard limit; only operator removal frees retained scratch.
        """
        need = attempt["obligation"]["limits"]["output_total_bytes"]
        retained = self._retained_scratch()
        room = self.profile.scratch_max_bytes - sum(r["bytes"] for r in retained)
        try:
            usage = os.statvfs(self.profile.scratch_mount)
            room = min(room, usage.f_bavail * usage.f_frsize)
        except OSError:
            pass  # verify_scratch refuses an unusable mount on the next line of defence
        if room >= need:
            return False
        log.warning(
            "Trial %s refused: scratch_full (%d bytes free, %d needed).", execution_id, room, need
        )
        self._cleanup_before_start(execution_id)
        self._end(
            attempt,
            "rejected",
            {
                "reason": "scratch_full",
                "detail": f"{max(room, 0)} bytes of scratch free, {need} needed",
                "retained_scratch": retained,
            },
        )
        return True

    def _scratch(self, execution_id: str) -> Path:
        return Path(self.profile.scratch_mount) / execution_id

    def _capture_conflict(self, attempt: dict) -> bool:
        """Whether capture is (or may be) active and the trial must not run beside it."""
        if attempt["obligation"]["capture_compatible"] and self.profile.capture_compatible:
            return False
        if not self.profile.capture_installed:
            return False
        return not capture_idle(
            Path(self.profile.capture_state_directory), self.engine, self.profile
        )

    def _check_capture(self, attempt: dict) -> None:
        """Fail closed unless capture is provably idle (or both sides declare compatibility)."""
        if self._capture_conflict(attempt):
            raise ValueError("Capture is active or its state cannot be verified; trial refused.")

    def _step_seen(self, execution_id: str, attempt: dict) -> None:
        if attempt.get("cancel"):
            self._cancel_before_start(execution_id, attempt)
            return
        obligation = attempt["obligation"]
        if self.profile.sim_only and obligation["origin"] != "sim":
            raise ValueError("This robot runs sim trials only.")
        self.profile.check_images(obligation)
        self.profile.check_limits(obligation["limits"])  # the limit it broke, before room
        if obligation["limits"]["tmpfs_bytes"] < MIN_TMPFS_BYTES:
            raise ValueError("tmpfs_bytes below 1 MiB is not supported.")
        if self._scratch_full(execution_id, attempt):
            return
        self._check_capture(attempt)
        facts = isolation.preflight(self.engine)
        runtimes = self._runtimes(facts, obligation["runtime_class"])
        profile_digest = isolation.profile_digest(runtimes["sut"], runtimes["driver"])
        if profile_digest != obligation["isolation_profile_digest"]:
            raise IsolationError("The obligation names a different isolation profile.")
        attempt["runtimes"] = runtimes
        attempt["isolation_profile_digest"] = profile_digest
        attempt["platform"] = facts.platform
        attempt["ncpu"] = facts.ncpu
        self._verify_scratch(
            self.engine,
            self.profile.scratch_host_path,
            self.profile.scratch_mount,
            self.profile.scratch_max_bytes,
            self._protected,
            facts.docker_root,
        )
        attempt["owner"] = self._owner()
        attempt["phase"] = "pulling"
        self.save()
        pulls: list = []
        self._pulls[execution_id] = (pulls, self._clock() + PULL_TIMEOUT_SECONDS)
        for key in ("driver_image", "software_image"):
            pulls.append(self.engine.pull(obligation[key], facts.platform))  # killed on failure

    def _runtimes(self, facts: isolation.EngineFacts, runtime_class: str) -> dict:
        sut_runtime = self.profile.sut_runtime_for(runtime_class)
        runtimes = {
            "sut": isolation.verify_runtime(sut_runtime, facts, "SUT"),
            "driver": isolation.verify_runtime(self.profile.driver_runtime, facts, "driver"),
        }
        for role in ("sut", "driver"):
            pid, memory = isolation.overheads(
                runtimes[role]["name"],
                facts,
                self.profile.pid_overhead,
                self.profile.memory_overhead,
            )
            runtimes[role].update(pid_overhead=pid, memory_overhead=memory)
        return runtimes

    def isolation_profile_digest(self, runtime_class: str) -> str:
        """Return this robot's isolation profile digest for a runtime class (verified now)."""
        runtimes = self._runtimes(isolation.preflight(self.engine), runtime_class)
        return isolation.profile_digest(runtimes["sut"], runtimes["driver"])

    def _step_pulling(self, execution_id: str, attempt: dict) -> None:
        pulls, deadline = self._pulls.get(execution_id, ([], 0.0))
        if attempt.get("cancel"):
            self._cancel_before_start(execution_id, attempt)
            return
        if not pulls:
            raise ValueError("Image pull state was lost; a retry is a new execution.")
        if self._clock() > deadline:
            raise ValueError("Image pull timed out.")  # _fail kills the pulls
        if any(pull.poll() is None for pull in pulls):
            return
        self._pulls.pop(execution_id, None)
        if any(pull.poll() != 0 for pull in pulls):
            raise ValueError("A pinned image could not be pulled.")
        obligation = attempt["obligation"]
        images = {}
        for role, key in (("driver", "driver_image"), ("sut", "software_image")):
            inspected = self.engine.inspect("image", obligation[key])
            images[role] = {
                "id": isolation.verify_image(inspected, obligation[key]),
                "env": (inspected.get("Config") or {}).get("Env") or [],
            }
        schema = self.read_schema(execution_id, images["driver"]["id"])
        contract.check_driver_schema(obligation, schema)
        attempt["images"] = images
        attempt["sut_port"] = schema["bagel"]["sut_port"]
        attempt["phase"] = "pulled"
        self.save()

    def read_schema(self, execution_id: str, image_id: str) -> dict:
        """Read the driver's parameter schema from a created, never-started container."""
        name = f"bagel-trial-{execution_id[4:20]}-schema"
        self.engine.run(
            [
                "create",
                "--name",
                name,
                "--label",
                f"{isolation.LABEL}={execution_id}",
                "--label",
                f"{isolation.OWNER_LABEL}={self.namespace}",
                "--network",
                "none",
                image_id,
            ]
        )
        try:
            data = self.engine.run_limited(
                ["cp", f"{name}:{SCHEMA_PATH}", "-"],
                limit=contract.MAX_PARAM_SCHEMA_BYTES + TAR_OVERHEAD,
            )
        finally:
            self.engine.run(["rm", "--force", name], check=False)
        try:
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                members = archive.getmembers()
                if len(members) != 1 or not members[0].isfile():
                    raise ValueError("Driver parameter schema must be one regular file.")
                if members[0].size > contract.MAX_PARAM_SCHEMA_BYTES:
                    raise ValueError("Driver parameter schema is too large.")
                raw = archive.extractfile(members[0]).read(contract.MAX_PARAM_SCHEMA_BYTES + 1)
        except tarfile.TarError as exc:
            raise ValueError("Driver parameter schema could not be read.") from exc
        return contract.load_param_schema(raw)

    def _plans(self, execution_id: str, attempt: dict) -> dict:
        obligation = attempt["obligation"]
        network = isolation.NetworkPlan(**attempt["network"])
        out = str(Path(self.profile.scratch_host_path) / execution_id)
        uids = {"sut": self.profile.sandbox_uid + 1, "driver": self.profile.sandbox_uid}
        plans = {}
        for role in ("sut", "driver"):
            runtime = attempt["runtimes"][role]
            plans[role] = isolation.ContainerPlan(
                name=f"{network.name}-{role}",
                role=role,
                image_id=attempt["images"][role]["id"],
                runtime=runtime["name"],
                uid=uids[role],
                limits=obligation["limits"],
                tmpfs_bytes=obligation["limits"]["tmpfs_bytes"],
                network=network,
                env=(
                    isolation.params_env(obligation["params"], attempt["sut_port"])
                    if role == "driver"
                    else {}
                ),
                mounts=(("bind", out, isolation.OUT, False),) if role == "driver" else (),
                pid_overhead=isolation.pid_headroom(
                    runtime["pid_overhead"], obligation["limits"]["pids"], attempt["ncpu"]
                ),
                memory_overhead=runtime["memory_overhead"],
            )
        return plans

    def _verify_all(self, attempt: dict, plans: dict) -> None:
        for role, plan in plans.items():
            isolation.verify_container(
                self.engine.inspect("container", plan.name), plan, attempt["images"][role]["env"]
            )

    def _step_pulled(self, execution_id: str, attempt: dict) -> None:
        if attempt.get("cancel"):  # before anything is created
            self._cancel_before_start(execution_id, attempt)
            return
        directory = self._scratch(execution_id)
        directory.mkdir(mode=0o700)  # must be fresh: never reuse another attempt's output
        self._chown(str(directory), self.profile.sandbox_uid, self.profile.sandbox_uid)
        for offset in range(isolation.NETWORK_ATTEMPTS):
            plan = isolation.plan_network(execution_id, self.profile.network_pool, offset)
            try:
                self.engine.run(isolation.network_args(plan, execution_id, self.namespace))
                break
            except EngineError:
                continue
        else:
            raise IsolationError("No free trial subnet in network_pool.")
        isolation.verify_network(self.engine.inspect("network", plan.name), plan, None)
        attempt["network"] = plan.__dict__
        self.save()
        plans = self._plans(execution_id, attempt)
        for plan_ in plans.values():
            self.engine.run(isolation.create_args(plan_, execution_id, self.namespace))
        self._verify_all(attempt, plans)
        attempt["phase"] = "verified"
        self.save()

    def _step_verified(self, execution_id: str, attempt: dict) -> None:
        if attempt.get("cancel"):  # created and verified, never started
            self._cancel_before_start(execution_id, attempt)
            return
        self._check_capture(attempt)  # again, immediately before any code runs
        plans = self._plans(execution_id, attempt)
        self._verify_all(attempt, plans)
        seconds = attempt["obligation"]["limits"]["wall_seconds"]
        if attempt.get("run_seconds"):
            seconds = min(seconds, attempt["run_seconds"])
        attempt["phase"] = "running"
        attempt["container_ids"] = {}
        self.save()
        self._deadlines[execution_id] = self._clock() + seconds
        started = time.monotonic()
        self._watches[execution_id] = {}
        for role in ("sut", "driver"):
            self.engine.run(["start", plans[role].name])
            self._watch(execution_id, attempt, role, plans[role].name)
        # Enforce wall_seconds independently of the worker's tick: a detached timer
        # kills the containers at the deadline even if the next tick is late.
        names = [plans["sut"].name, plans["driver"].name]
        # Only the time left until the recorded deadline: starting the containers and
        # attaching the watchers never extends the obligation's wall limit.
        remaining = max(0.0, seconds - (time.monotonic() - started))
        timer = threading.Timer(remaining, self._deadline_kill, (execution_id, names))
        timer.daemon = True
        self._timers[execution_id] = timer
        timer.start()
        self.save()

    def _deadline_kill(self, execution_id: str, names: list[str]) -> None:
        """Kill an attempt's containers at its deadline (runs on the timer thread).

        It first records which containers had already exited by themselves: the
        timer's own observation, not a wall-clock comparison with FinishedAt, decides
        whether the deadline ended the trial (an NTP step cannot change the class).
        """

        def look(name: str) -> bool:
            try:
                inspected = self.engine.inspect("container", name, timeout=DEADLINE_INSPECT_SECONDS)
                state = (inspected or {}).get("State") or {}
            except Exception:  # unknown (or slow) means still running: the timer decides
                return False
            return state.get("Status") in ("exited", "dead")

        role = {name: "sut" if name.endswith("-sut") else "driver" for name in names}
        exited = {role[name] for name in names if look(name)}
        # The looks are sequential: a container seen running may have exited before
        # a later look saw the other one exited. Look again at those seen running; any
        # that exited in between leaves the order unknown here, so both are recorded
        # and the exit-order logic (FinishedAt) decides instead of the singleton.
        if exited and len(exited) < len(names):
            exited |= {role[n] for n in names if role[n] not in exited and look(n)}
        attempt = self.state["attempts"].get(execution_id) or {}
        if attempt.get("phase") not in TERMINAL:
            self._deadline_fired[execution_id] = exited
        self.engine.run(["kill", *names], check=False)

    def _watch(self, execution_id: str, attempt: dict, role: str, name: str) -> None:
        """Attach the cgroup watcher (PID and memory events) to a just-started container."""
        inspected = self.engine.inspect("container", name) or {}
        container_id = inspected.get("Id") or ""
        attempt["container_ids"][role] = container_id
        root = Path(self.profile.host_cgroup_root)
        deadline = time.monotonic() + CGROUP_ATTACH_SECONDS
        state: dict = {}
        while True:
            cgroup = pids.find_cgroup(root, container_id)
            if cgroup is not None:
                self._watches[execution_id][role] = pids.PidsWatch(cgroup)
                return
            state = (self.engine.inspect("container", name) or {}).get("State") or {}
            if state.get("Status") in ("exited", "dead") or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if state.get("Status") not in ("exited", "dead"):
            # Running but unclassifiable: stop it rather than run unmonitored.
            attempt["cancel"] = attempt.get("cancel") or "pids_unmonitored"

    def _step_running(self, execution_id: str, attempt: dict) -> None:
        plans = self._plans(execution_id, attempt)
        network = isolation.NetworkPlan(**attempt["network"])
        seen = {role: self.engine.inspect("container", p.name) or {} for role, p in plans.items()}
        states = {role: (c.get("State") or {}) for role, c in seen.items()}
        attempt["roles"] = {
            role: {
                "status": state.get("Status"),
                "exit_code": state.get("ExitCode"),
                "oom_killed": bool(state.get("OOMKilled")),
                "error": str(state.get("Error") or "")[:300],
            }
            for role, state in states.items()
        }
        attempt["image_verified"] = all(
            seen[role].get("Image") == attempt["images"][role]["id"] for role in plans
        )
        running = {
            c.get("Id") for role, c in seen.items() if states[role].get("Status") == "running"
        }
        try:
            isolation.verify_network(self.engine.inspect("network", network.name), network, running)
        except IsolationError:
            self._stop(attempt, "isolation_violation")
            return
        done = {r for r, s in states.items() if s.get("Status") in ("exited", "dead")}
        if not attempt.get("cancel") and self._capture_conflict(attempt):
            attempt["cancel"] = "capture_active"  # capture started under the trial: stop it
        # Read the timer's record once: it may fire at any point of this tick, and every
        # branch below must decide from the same value.
        fired = self._deadline_fired.get(execution_id)
        if fired is not None and not fired <= done:
            if execution_id not in self._deferred:
                # The timer saw an exit that this tick's (earlier) inspect did not:
                # decide on the next tick, from fresh state, never a stale ExitCode.
                self._deferred.add(execution_id)
                return
            # Still unseen a tick later (e.g. removed from outside): decide from the
            # steps below, never wait forever.
            self._deadline_fired.pop(execution_id, None)
            fired = None
        if fired is not None:
            self._deadline_fired.pop(execution_id, None)
        if attempt.get("cancel"):
            reason = attempt["cancel"]
            self._stop(attempt, reason if reason in DECIDED else "cancelled")
        elif fired is not None and not fired:
            self._stop(attempt, "timeout")  # the deadline timer killed the containers
        elif fired is not None or done:
            # Either a container exited by itself, or it had already exited when the
            # timer fired: that exit ended the trial; the exit-order logic classifies it.
            # Exited before the timer killed the other: that one was first.
            first = next(iter(fired)) if fired and len(fired) == 1 else None
            self._classify_exit(attempt, states, done, first)
        elif self._clock() > self._deadlines.get(execution_id, 0.0):
            self._stop(attempt, "timeout")

    def _classify_exit(
        self, attempt: dict, states: dict, done: set, first: str | None = None
    ) -> None:
        """Classify a trial that one of its containers ended by exiting."""
        first = first or _first_exit(states)
        if done == {"sut", "driver"} and first == "driver":
            self._stop(attempt, "ok" if states["driver"].get("ExitCode") == 0 else "driver_error")
        elif "sut" in done:
            if "driver" in done and first is None:
                attempt["exit_order_ambiguous"] = True  # tie or unreadable FinishedAt
            self._stop(attempt, "sut_exited")
        else:
            self._stop(attempt, "ok" if states["driver"].get("ExitCode") == 0 else "driver_error")

    def _stop(self, attempt: dict, exit_class: str) -> None:
        attempt["exit_class"] = exit_class
        attempt["phase"] = "stopping"
        self.save()

    def _cancel_timer(self, execution_id: str) -> None:
        timer = self._timers.pop(execution_id, None)
        if timer is not None:
            timer.cancel()

    def _finish_watches(self, execution_id: str, attempt: dict) -> None:
        # The deadline timer is not cancelled here: it stays armed until removal of
        # the containers is confirmed (_step_removing), so a stuck rm is still bounded.
        watches = self._watches.pop(execution_id, {})
        for watch in watches.values():
            watch.stop()
        pids_hit = {role: w.events for role, w in watches.items() if w.exceeded}
        oom_hit = {role: w.oom_kills for role, w in watches.items() if w.oom_kills}
        if pids_hit:
            attempt["pids_events"] = pids_hit
        if oom_hit:
            attempt["oom_events"] = oom_hit

    def _step_stopping(self, execution_id: str, attempt: dict) -> None:
        self._finish_watches(execution_id, attempt)  # final reading before the cgroups go
        attempt["exit_class"] = classify(attempt)
        names = self.engine.labelled("container", f"{isolation.LABEL}={execution_id}")
        spawned = [self.engine.spawn(["rm", "--force", "--volumes", *names])] if names else []
        attempt["phase"] = "removing"
        self.save()
        self._removals[execution_id] = (spawned, self._clock() + REMOVE_TIMEOUT_SECONDS)

    def _step_removing(self, execution_id: str, attempt: dict) -> bool | None:
        spawned, deadline = self._removals.get(execution_id, ([], self._clock()))
        if any(p.poll() is None for p in spawned) and self._clock() < deadline:
            return False  # still waiting on rm: no engine call made, so no engine evidence
        for process in spawned:
            if process.poll() is None:
                process.kill()
        self._removals.pop(execution_id, None)
        for network in self.engine.labelled("network", f"{isolation.LABEL}={execution_id}"):
            self.engine.run(["network", "rm", network], check=False)
        if self._survivors(execution_id):
            self._force_remove(execution_id)
        if self._survivors(execution_id):
            # Could not remove it: block new trials only, keep evidence, end the attempt.
            self.state["recovery_blocked"] = True
            attempt["removal_failed"] = True
            if self._live(execution_id):
                # The timer may still kill it at the deadline: it stays armed (_end
                # does not disarm it for a removal_failed end).
                # It may still write its output: collecting now could record evidence
                # that changes afterwards. Keep the scratch, collect nothing.
                self._end(
                    attempt,
                    "interrupted",
                    {
                        "reason": "removal_failed",
                        "exit_class": attempt.get("exit_class"),
                        "scratch_retained": True,
                    },
                )
                return
        self._cancel_timer(execution_id)  # removal confirmed (or only exited survivors)
        attempt["phase"] = "stopped"
        self.save()

    def _step_stopped(self, execution_id: str, attempt: dict) -> None:
        published_left = (
            attempt.get("collect_attempts", 0) >= COLLECT_ATTEMPTS
            and not attempt.get("finishing_published")
            and self._published_manifest(execution_id) is not None
        )
        if published_left:
            # The last collection published before the worker died. Finishing it means
            # (re)stamping every file, which hashes whole files: never inline on the
            # worker's thread. One more detached, deadline-bounded collection takes the
            # published path (lock, fence and commit decision); it is allowed once.
            attempt["finishing_published"] = True
        elif attempt.get("collect_attempts", 0) >= COLLECT_ATTEMPTS:
            # The count is journaled before each collection starts, so a collection that
            # crashes the worker every time still reaches the cap: no crash loop in the
            # shared application worker.
            log.warning("Trial %s collection attempts exhausted.", execution_id)
            self._drop_staging(execution_id)
            self._discard_unpublished(execution_id)  # e.g. stamped, then the worker died
            result = {
                "reason": "collect_attempts_exhausted",
                "exit_class": attempt.get("exit_class"),
                "scratch_retained": True,
            }
            if attempt.get("recovered"):
                result["started"] = True
            self._end(attempt, "interrupted", result)
            return
        holder: dict = {
            "fence": threading.Event(),
            "lock": threading.Lock(),  # held by the collector across its writes
            "decide": threading.Lock(),  # never held across I/O: commit vs. fence
        }

        def commit(manifest: dict) -> bool:
            """Record the commit unless the attempt was already given up (fenced)."""
            with holder["decide"]:
                if holder["fence"].is_set():
                    return False
                holder["manifest"] = manifest
                return True

        holder["commit"] = commit
        thread = threading.Thread(
            target=self._collect_into,
            args=(execution_id, attempt, holder, bool(attempt.get("recovered"))),
            daemon=True,
        )
        attempt["phase"] = "collecting"
        attempt["collect_attempts"] = attempt.get("collect_attempts", 0) + 1
        self.save()
        thread.start()
        self._collections[execution_id] = (thread, holder, self._clock() + COLLECT_TIMEOUT_SECONDS)

    def _step_collecting(self, execution_id: str, attempt: dict) -> None:
        thread, holder, deadline = self._collections.get(execution_id, (None, {}, 0.0))
        if thread is None:  # lost across a restart: start again (idempotent)
            attempt["phase"] = "stopped"
            self.save()
            return
        if thread.is_alive() and self._clock() < deadline:
            return
        self._collections.pop(execution_id, None)
        if thread.is_alive():
            # Fence under the collector's lock: either it already committed (then the
            # attempt finishes normally) or it can never commit after this point. The
            # tick never waits for the lock: while the collector holds it (renaming,
            # stamping, writing the manifest) we look again on the next tick, so slow
            # storage cannot stall the worker loop or application delivery.
            if not self._fence(execution_id, attempt, thread, holder, deadline):
                return
        if "manifest" not in holder or "error" in holder:
            # No commit, or the collection raised (a failed stamp included): never
            # finish with a manifest whose outputs were not all stamped.
            holder.pop("manifest", None)
            reason = "collect_timeout" if thread.is_alive() else "collect_failed"
            log.warning("Trial %s %s: %s", execution_id, reason, holder.get("error", ""))
            if attempt["collect_attempts"] < COLLECT_ATTEMPTS and not thread.is_alive():
                attempt["phase"] = "stopped"  # retry into a fresh directory
                self.save()
                return
            if not thread.is_alive():  # a live thread removes its own staging
                self._drop_staging(execution_id)
            result = {
                "reason": reason,
                "exit_class": attempt.get("exit_class"),
                "scratch_retained": True,
            }
            if attempt.get("recovered"):
                result["started"] = True
            self._end(attempt, "interrupted", result)
            return
        self._finish(attempt, holder["manifest"])

    def _fence(
        self, execution_id: str, attempt: dict, thread: object, holder: dict, deadline: float
    ) -> bool:
        """Fence a late collection without waiting; return False if the tick must stop."""
        if not holder["lock"].acquire(blocking=False):
            if self._clock() < deadline + COMMIT_GRACE_SECONDS:
                self._collections[execution_id] = (thread, holder, deadline)  # look again
            else:
                self._commit_timeout(execution_id, attempt, holder)
            return False
        try:
            if "manifest" not in holder:
                holder["fence"].set()
        finally:
            holder["lock"].release()
        return True

    def _commit_timeout(self, execution_id: str, attempt: dict, holder: dict) -> None:
        """Give up on a commit hung on storage; the result never references it.

        Commit and fence are decided under ``holder["decide"]`` (never held across
        I/O): either the collector recorded its commit first, and the attempt finishes
        with it, or the fence wins and the collector rolls its writes back and leaves
        the scratch in place, as the result says.
        """
        with holder["decide"]:
            committed = "manifest" in holder
            if not committed:
                holder["fence"].set()
        if committed:
            self._finish(attempt, holder["manifest"])
            return
        log.warning("Trial %s commit_timeout: storage did not finish.", execution_id)
        result = {
            "reason": "commit_timeout",
            "exit_class": attempt.get("exit_class"),
            "scratch_retained": True,
        }
        if attempt.get("recovered"):
            result["started"] = True
        self._end(attempt, "interrupted", result)

    def _finish(self, attempt: dict, manifest: dict) -> None:
        if attempt.get("recovered"):  # the worker restarted mid-attempt: partial evidence only
            self._end(attempt, "interrupted", {"started": True, **manifest})
            return
        if attempt["exit_class"] in FAILED_CLASSES:
            status = "interrupted"  # a failure stopped it, not a decision
        elif attempt["exit_class"] in CANCELLED_CLASSES:
            status = "cancelled"
        else:
            status = "executed"
        self._end(attempt, status, self._summary(attempt, manifest))

    def _summary(self, attempt: dict, manifest: dict) -> dict:
        return {
            "exit_class": attempt["exit_class"],
            "roles": attempt.get("roles", {}),
            "pids_events": attempt.get("pids_events"),
            "oom_events": attempt.get("oom_events"),
            "image_verified": attempt.get("image_verified", False),
            "runtimes": attempt.get("runtimes"),
            "isolation_profile_digest": attempt.get("isolation_profile_digest"),
            "obligation_digest": attempt.get("obligation_digest"),
            "removal_failed": attempt.get("removal_failed", False),
            **({"exit_order_ambiguous": True} if attempt.get("exit_order_ambiguous") else {}),
            **({"failure": attempt["failure"]} if attempt.get("failure") else {}),
            **manifest,
        }

    # --- collection, cleanup, recovery -------------------------------------------------------

    def _collect_into(
        self, execution_id: str, attempt: dict, holder: dict, partial: bool = False
    ) -> None:
        try:
            holder["manifest"] = self._collect(
                execution_id,
                attempt,
                partial=partial,
                fence=holder.get("fence"),
                lock=holder.get("lock"),
                commit=holder.get("commit"),
            )
        except Exception as exc:
            holder["error"] = f"{type(exc).__name__}: {exc}"[:300]

    def _collect(  # noqa: PLR0913 -- the fence protocol's three parts are explicit
        self,
        execution_id: str,
        attempt: dict,
        *,
        partial: bool,
        fence: threading.Event | None = None,
        lock: threading.Lock | None = None,
        commit: Callable[[dict], None] | None = None,
    ) -> dict:
        """Collect into a fresh directory, then rename it into place (idempotent).

        ``commit`` is called with the manifest inside the locked block, at the commit
        point itself: work after it (removing scratch) can never make a committed
        collection look unfinished to the timeout path.
        """
        base = self.root / "executions" / execution_id
        final = base / "artifacts"
        manifest_path = base / "manifest.json"
        if final.exists() and manifest_path.exists():
            # Already collected before a restart, maybe before its outputs were stamped
            # or scratch was removed. Finish both, through the same lock and commit
            # decision as a fresh collection: a fenced attempt stamps and deletes nothing.
            published = load(manifest_path)
            paths = [final / f["path"] for f in published.get("files", [])]
            with lock or contextlib.nullcontext():
                if fence is not None and fence.is_set():
                    raise TimeoutError("Collection finished after its attempt ended; discarded.")
                try:
                    self._restamp(paths, attempt.get("owner"), fence)  # idempotent
                    committed = commit is None or commit(published)
                except Exception:
                    self._rollback(paths, final, manifest_path)  # as the fresh path does
                    raise
                if not committed:
                    self._rollback(paths, final, manifest_path)  # given up: never valid
                    raise TimeoutError("Collection finished after its attempt ended.")
            shutil.rmtree(self._scratch(execution_id), ignore_errors=True)
            return published
        base.mkdir(parents=True, exist_ok=True)
        for stale in base.glob("artifacts.partial-*"):
            shutil.rmtree(stale, ignore_errors=True)
        self._discard_unpublished(execution_id)  # stale, unpublished: invalidate first
        shutil.rmtree(final, ignore_errors=True)
        staging = base / f"artifacts.partial-{os.getpid()}-{time.monotonic_ns()}"
        result = collect(self._scratch(execution_id), staging, attempt["obligation"]["limits"])
        manifest = {**result.manifest(), "partial": partial}
        paths = [final / f["path"] for f in result.files]
        # Every write that makes evidence visible (rename, stamps, manifest) happens under
        # one lock, and the commit is decided against the fence under ``decide`` (never
        # held across I/O) only after them: a commit is recorded only once its outputs
        # are stamped. A fenced commit invalidates its stamps and rolls its writes back.
        with lock or contextlib.nullcontext():
            if fence is not None and fence.is_set():
                shutil.rmtree(staging, ignore_errors=True)
                raise TimeoutError("Collection finished after its attempt ended; discarded.")
            os.replace(staging, final)
            try:
                self._stamp(paths, attempt.get("owner"))
                atomic(manifest_path, manifest)
                committed = commit is None or commit(manifest)
            except Exception:
                self._rollback(paths, final, manifest_path)  # a failed stamp: no commit
                raise
            if not committed:
                # Fenced while the writes ran (commit_timeout): undo them, keep scratch.
                self._rollback(paths, final, manifest_path)
                raise TimeoutError("Collection finished after its attempt ended; rolled back.")
        shutil.rmtree(self._scratch(execution_id), ignore_errors=True)
        return manifest

    def _restamp(
        self, paths: list[Path], owner: dict | None, fence: threading.Event | None
    ) -> None:
        """Stamp a published collection, retrying a few times unless the attempt is fenced."""
        for pause in (*RESTAMP_BACKOFF_SECONDS, None):
            try:
                self._stamp(paths, owner)
                return
            except Exception as exc:
                if pause is None or (fence is not None and fence.is_set()):
                    raise
                log.warning("Trial output re-stamp failed (%s); retrying.", type(exc).__name__)
                time.sleep(pause)

    def _rollback(self, paths: list[Path], final: Path, manifest_path: Path) -> None:
        """Undo an uncommitted collection: stamps invalidated, manifest and copies gone."""
        try:
            self._unstamp(paths)  # delete the ownership records; never reads the files
        finally:
            manifest_path.unlink(missing_ok=True)
            shutil.rmtree(final, ignore_errors=True)

    def _discard_artifacts(self, execution_id: str) -> None:
        """Invalidate every stamp under artifacts/, then remove it and the manifest.

        The one rule for evidence that was never published (or whose attempt gave the
        commit up): it is never valid. Every file actually on disk is walked, not the
        manifest's list, so stamps written before a crash are invalidated too.
        """
        base = self.root / "executions" / execution_id
        final, manifest_path = base / "artifacts", base / "manifest.json"
        if not final.exists() and not manifest_path.exists():
            return
        files = [p for p in final.rglob("*") if p.is_file() and not p.is_symlink()]
        self._rollback(files, final, manifest_path)

    def _discard_unpublished(self, execution_id: str) -> None:
        """Apply the rule to an artifacts/ without a (readable) published manifest."""
        final = self.root / "executions" / execution_id / "artifacts"
        if not final.exists():
            return
        state, _ = self._manifest_state(execution_id)
        if state == "unavailable":
            log.warning(
                "Trial %s manifest unreadable; its evidence is left in place.", execution_id
            )
        elif state != "published":
            self._discard_artifacts(execution_id)

    def _manifest_state(self, execution_id: str) -> tuple[str, dict | None]:
        """Read the manifest: published, absent, invalid, or unavailable.

        Absent (no file) and invalid (not JSON, not an object) mean unpublished.
        Unavailable (any other read error, e.g. EIO or EMFILE) means unknown: nothing
        may be discarded on it, since a valid published collection may be behind it.
        """
        try:
            manifest = load(self.root / "executions" / execution_id / "manifest.json")
        except FileNotFoundError:
            return "absent", None
        except ValueError:
            return "invalid", None
        except OSError:
            return "unavailable", None
        return ("published", manifest) if isinstance(manifest, dict) else ("invalid", None)

    def _published_manifest(self, execution_id: str) -> dict | None:
        if not (self.root / "executions" / execution_id / "artifacts").exists():
            return None
        state, manifest = self._manifest_state(execution_id)
        return manifest if state == "published" else None

    def _discardable(self, execution_id: str) -> bool:
        """Whether leftovers may be discarded: never on an unavailable manifest read."""
        if self._manifest_state(execution_id)[0] != "unavailable":
            return True
        log.warning("Trial %s manifest unreadable; its evidence is left in place.", execution_id)
        return False

    def _drop_staging(self, execution_id: str) -> None:
        for stale in (self.root / "executions" / execution_id).glob("artifacts.partial-*"):
            shutil.rmtree(stale, ignore_errors=True)

    def _live(self, execution_id: str) -> bool:
        """Whether any surviving container of the attempt is (or may be) running."""
        for name in self.engine.labelled("container", f"{isolation.LABEL}={execution_id}"):
            state = (self.engine.inspect("container", name) or {}).get("State") or {}
            if state.get("Status") not in ("exited", "dead"):
                return True
        return False

    def _force_remove(self, execution_id: str) -> None:
        """Remove an attempt's containers and network now (each call is engine-bounded)."""
        label = f"{isolation.LABEL}={execution_id}"
        containers = self.engine.labelled("container", label)
        if containers:
            self.engine.run(["rm", "--force", "--volumes", *containers], check=False)
        for network in self.engine.labelled("network", label):
            self.engine.run(["network", "rm", network], check=False)

    def _owned(self, kind: str) -> list[str]:
        """Return the trial resources of ``kind`` that this executor owns.

        Selected by label filters, never by inspecting: a failed or empty inspect can
        never make another executor's resource look like ours (fail closed). Ours
        carry our owner label; the fleet executor also owns resources with no owner
        label at all, left by versions before the label existed. LocalBackend never
        touches those.
        """
        owned = set(self.engine.labelled(kind, f"{isolation.OWNER_LABEL}={self.namespace}"))
        if not self._local_dev:
            trial = set(self.engine.labelled(kind, isolation.LABEL))
            with_owner = set(self.engine.labelled(kind, isolation.OWNER_LABEL))
            owned |= trial - with_owner
        return sorted(owned)

    def _sweep(self) -> bool:
        """Remove this executor's trial containers and networks; return whether any survive."""
        for kind in ("container", "network"):
            for orphan in self._owned(kind):
                args = (
                    ["rm", "--force", orphan] if kind == "container" else ["network", "rm", orphan]
                )
                self.engine.run(args, check=False)
        return self._survivors()

    def _survivors(self, execution_id: str | None = None) -> bool:
        if execution_id is None:
            return bool(self._owned("container") or self._owned("network"))
        label = f"{isolation.LABEL}={execution_id}"
        return bool(
            self.engine.labelled("container", label) or self.engine.labelled("network", label)
        )

    def _claim_scratch(self) -> None:
        """Mark the scratch mount as the fleet executor's (best effort)."""
        if self._local_dev:
            return
        try:
            atomic(
                Path(self.profile.scratch_mount) / SCRATCH_OWNER_FILE,
                {"mode": "fleet", "root": str(self.root)},
            )
        except OSError as exc:
            log.warning("Trial scratch ownership not recorded: %s", type(exc).__name__)

    def recover(self) -> None:
        """At process start, before any request: remove everything left behind, keep evidence.

        Only surviving containers or networks block, and only new trials. Started
        attempts are not collected here: they go back to ``stopped`` and the normal
        detached, deadline-bounded collection finishes them on later ticks, so a slow or
        huge recovery never delays application reconciliation (installs and rollbacks).
        They then end as interrupted, with partial evidence or the collection error.
        """
        for execution_id, attempt in self.state["attempts"].items():
            if attempt["phase"] not in TERMINAL:
                self._discard_unpublished(execution_id)  # never published: never valid
            else:
                self._recover_ended(execution_id, attempt)
        self._claim_scratch()
        # Journal first, engine second: an unreachable engine must not leave an attempt
        # in a phase whose in-memory state (pulls, watches, deadlines) is gone.
        for execution_id, attempt in self.state["attempts"].items():
            if attempt["phase"] in TERMINAL:
                continue
            if attempt["phase"] in STARTED:
                attempt["recovered"] = True
                if attempt["phase"] in ("running", "stopping", "removing"):
                    # Through the survivor-checked removal step before any collection.
                    attempt["phase"] = "removing"
                else:
                    attempt["phase"] = "stopped"  # collected on later ticks, off this path
                self.save()
            else:
                shutil.rmtree(self._scratch(execution_id), ignore_errors=True)
                self._end(attempt, "interrupted", {"started": False})
        try:
            blocked = self._sweep()
            unswept = False
        except (EngineError, OSError) as exc:
            log.warning("Trial recovery could not reach the engine: %s", type(exc).__name__)
            self.engine_unavailable = {"since": _utcnow(), "detail": str(exc)[:300]}
            blocked, unswept = True, True  # the sweep is owed; the tick runs it later
        self.state["recovery_blocked"] = blocked
        self.state["recovery_unswept"] = unswept
        self.save()

    def _recover_ended(self, execution_id: str, attempt: dict) -> None:
        """Finish the discard a terminal attempt's end could not do safely."""
        if (attempt.get("result") or {}).get("reason") == "commit_timeout":
            # Its collector may have written after the end was journaled.
            self._discard_artifacts(execution_id)
        elif attempt.get("discard_pending"):
            self._retry_discard(execution_id, attempt)
        # Any other terminal attempt is left alone, its manifest not even re-read:
        # _end() already guaranteed that it holds no unreferenced evidence.

    def _retry_discard(self, execution_id: str, attempt: dict) -> bool:
        """_end() could not read the manifest; discard only once it reads again."""
        if not self._discardable(execution_id):
            return False
        self._discard_artifacts(execution_id)
        del attempt["discard_pending"]
        return True


def _present(path: Path) -> bool:
    """Path.exists() that never raises (3.10 and 3.11 raise PermissionError).

    Unknown counts as present: retained scratch is never silently assumed freed.
    """
    try:
        return path.exists()
    except OSError:
        return True


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _tree_bytes(directory: Path) -> int:
    """Allocated bytes under ``directory``, bounded by ``SIZE_WALK_ENTRIES`` entries."""
    total, seen, stack = 0, 0, [directory]
    while stack and seen < SIZE_WALK_ENTRIES:
        try:
            entries = os.scandir(stack.pop())
        except OSError:
            continue
        with entries:
            for entry in entries:
                seen += 1
                if seen > SIZE_WALK_ENTRIES:
                    break
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += getattr(info, "st_blocks", 0) * 512 or info.st_size
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
    return total


FINISHED_AT = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)")


def _finished_ns(state: dict) -> int | None:
    """Parse the engine's ``State.FinishedAt`` (RFC 3339, nanoseconds); None if unusable."""
    value = state.get("FinishedAt")
    match = FINISHED_AT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    base, fraction, zone = match.groups()
    try:
        moment = datetime.fromisoformat(base + ("+00:00" if zone == "Z" else zone))
    except ValueError:
        return None
    if moment.year <= 1:  # the engine's zero time: never finished
        return None
    seconds = int(moment.timestamp())
    return seconds * 1_000_000_000 + int((fraction or "").ljust(9, "0"))


def _first_exit(states: dict) -> str | None:
    """Which of driver and SUT finished first; None on a tie or unusable timestamps."""
    sut, driver = _finished_ns(states["sut"]), _finished_ns(states["driver"])
    if sut is None or driver is None or sut == driver:
        return None
    return "sut" if sut < driver else "driver"


def classify(attempt: dict) -> str:
    """Decide the exit class from both containers and the cgroup events.

    Our own decisions first; then hard limits hit by either container; then how the
    trial ended. (runsc does not report runtime errors through the engine, so there is
    no separate sandbox-failure class: a crashed sandbox shows as its exit.)
    """
    provisional = attempt.get("exit_class") or "cancelled"
    if provisional in DECIDED or provisional in FAILED_CLASSES:
        return provisional
    if attempt.get("pids_events"):
        return "pids_exceeded"
    roles = attempt.get("roles", {})
    if attempt.get("oom_events") or any(r.get("oom_killed") for r in roles.values()):
        return "oom"
    return provisional


def capture_idle(directory: Path, engine: Engine | None = None, profile: object = None) -> bool:
    """Read the capture supervisor's journal (mounted read-only). Unknown is never idle.

    Busy when a capture is active, or when one is being activated: the supervisor
    journals ``desired`` before preparing and sets ``active`` only after activation.
    The journal must exist (the supervisor writes it on its first pass), so an empty
    or mis-pointed directory fails closed. A containerized worker must also show,
    by self-inspection, that the directory is a read-only mount.
    """
    if not directory.is_dir() or not _capture_mount_ok(directory, engine):
        return False
    journal = directory / "journal.json"
    try:
        state = load(journal)
    except (OSError, ValueError):
        return False
    if not isinstance(state, dict):
        return False
    active, desired = state.get("active"), state.get("desired")
    if active is not None and not isinstance(active, dict):
        return False
    if desired is not None and not isinstance(desired, dict):
        return False
    running = bool(active) and active.get("operation", "activate") != "stop"
    activating = (
        bool(desired)
        and desired.get("operation", "activate") != "stop"
        and state.get("failed_target") != desired.get("target_id")
        and (
            not active
            or active.get("operation", "activate") == "stop"
            or active.get("target_id") != desired.get("target_id")
        )
    )
    return not running and not activating


def _capture_mount_ok(directory: Path, engine: Engine | None) -> bool:
    """In a container, the capture state must be a read-only mount of the worker."""
    if not scratch.containerized():
        return True
    if engine is None:
        return False
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text()
        own = engine.inspect("container", scratch.own_container_id(mountinfo)) or {}
    except (OSError, EngineError, IsolationError):
        return False
    mounts = [m for m in own.get("Mounts") or [] if m.get("Destination") == str(directory)]
    return len(mounts) == 1 and mounts[0].get("RW") is False


def _identity_directory(directory: Path | None) -> Path:
    from bagel_mcp.settings import settings

    return Path(directory) if directory is not None else Path(settings.FLEET_IDENTITY_DIRECTORY)


def _current_owner(directory: Path | None = None) -> dict | None:
    """Return the installation that owns new outputs, from the given identity directory."""
    from bagel_mcp.sink.publish import capture_metadata

    return capture_metadata.current_owner(_identity_directory(directory))


def _enrolled_tenant(directory: Path | None = None) -> str | None:
    """Return the tenant of this robot's enrolled identity, cross-checked with its certificate.

    The tenant in identity.yaml must match the client certificate's CN, which is
    ``{tenant}/{robot}``; a mismatch is refused, never resolved in either's favour.
    Returns None when the robot is not enrolled.
    """
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    from bagel_mcp.sink.publish import FleetNotEnrolledError
    from bagel_mcp.sink.publish.identity import load_identity

    try:
        identity = load_identity(_identity_directory(directory))
        certificate = x509.load_pem_x509_certificate(identity.cert_path.read_bytes())
    except (OSError, ValueError, FleetNotEnrolledError):
        return None
    names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if [n.value for n in names] != [identity.tenant + "/" + identity.robot_id]:
        raise ValueError(
            "Enrolled identity mismatch: identity.yaml tenant/robot does not match the"
            " certificate CN; trials refused."
        )
    return identity.tenant


def _unstamp_outputs(paths: list[Path]) -> None:
    """Delete the ownership records of ``paths`` without reading the files.

    A missing record already counts as unstamped for the uploader and the edge query.
    """
    from bagel_mcp.sink.publish import capture_metadata

    for path in paths:
        try:
            capture_metadata.metadata_path(Path(path)).unlink(missing_ok=True)
        except (OSError, ValueError):  # ValueError: a misconfigured ownership directory
            log.warning("Trial output stamp not removed; it stays unverifiable locally.")


def _stamp_outputs(paths: list[Path], owner: dict | None) -> None:
    """Stamp every output, or raise: any unstamped output fails the collection."""
    from bagel_mcp.sink.publish import capture_metadata

    failed = capture_metadata.stamp_outputs(paths, owner)
    if failed:
        raise OSError(f"Trial output stamp failed for {len(failed)} of {len(paths)} files.")
