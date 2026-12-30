"""Supervised application delivery worker sharing the enrolled fleet identity."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import subprocess
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path

import httpx

from bagel_mcp.sink.publish.applications import contract
from bagel_mcp.sink.publish.applications.runtime import DockerRuntime
from bagel_mcp.sink.publish.delivery.main import Channel as CaptureChannel
from bagel_mcp.sink.publish.delivery.main import atomic, timestamp

log = logging.getLogger("fleet-applications")


class Channel(CaptureChannel):
    """Reuse certificate loading/rotation, with a separate application API."""

    def model_download(self, target_id: str) -> dict:
        """Use the existing device certificate to fetch an assigned model only."""
        from bagel_mcp.sink.publish.uploads import UploadClient

        return UploadClient(self.identity.parent).request(
            "model-download", {"target_id": target_id}
        )

    def request(self, method: str, route: str, body: dict | None = None) -> dict:
        """Send an application request using the current enrolled certificate."""
        _, url, context = self.config()
        with httpx.Client(verify=context, trust_env=False, timeout=15) as client:
            response = client.request(method, url + "/v1/applications/" + route, json=body)
            response.raise_for_status()
            return response.json()


class Agent:
    """Journal attempts, reconcile running containers, and fence every activation."""

    def __init__(
        self,
        root: Path | str,
        channel: Channel,
        config: dict,
        runtime_factory: Callable = DockerRuntime,
    ) -> None:
        """Load durable attempts without starting an application."""
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "agent.json"
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {"attempts": {}}
        self.channel, self.config, self.runtime_factory = channel, config, runtime_factory
        self.runtimes = {}
        # This process alone knows that activation has not begun after a lost ack.
        self._awaiting_admission: set[str] = set()
        # Application installs and rollbacks always take precedence over a trial: the
        # trial executor stops any in-flight trial before an activation's effects.
        self.before_activation: Callable[[], None] = lambda: None

    def save(self) -> None:
        """Persist attempt state before effects or reports."""
        atomic(self.path, self.state)

    def observe(
        self, job: dict, status: str, current: dict | None, detail: str = "", health: str = ""
    ) -> None:
        """Persist and submit a sequenced runtime observation."""
        if status not in ("verifying", "applying"):
            self._awaiting_admission.discard(job["target_id"])
        if status == "rolled_back" and not health:
            health = "Previous container HEALTHCHECK passed."
        attempt = self.state["attempts"].setdefault(job["target_id"], {"sequence": job["sequence"]})
        attempt["sequence"] = max(attempt["sequence"], job["sequence"]) + 1
        attempt["pending"] = {
            "target_id": job["target_id"],
            "sequence": attempt["sequence"],
            "status": status,
            "observed_digest": contract.digest(current) if current else None,
            "detail": detail[:1000],
            "health_detail": health[:1000],
        }
        if status == "applying":
            # Once admission intent is persisted, restart must never initiate it again.
            attempt["started"] = True
            self._awaiting_admission.add(job["target_id"])
        self.save()
        self.flush(attempt)

    def flush(self, attempt: dict) -> None:
        """Retry the exact pending observation without changing its sequence."""
        if not attempt.get("pending"):
            return
        try:
            self.channel.request("POST", "report", attempt["pending"])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == HTTPStatus.CONFLICT:
                attempt.pop("pending", None)
                self.save()
            raise
        if attempt["pending"]["status"] == "applying":
            attempt["admitted"] = True
        attempt.pop("pending", None)
        self.save()

    def tick(self) -> None:  # noqa: C901 -- ordered journal/effect state machine
        """Reconcile current identity, local state and the latest authorized attempts."""
        response = self.channel.request("GET", "next")
        ident = response["identity"]
        tenant, robot = self.channel.current_identity()
        if (ident["tenant_id"], ident["robot_id"]) != (tenant, robot):
            raise ValueError("Fleet service returned a different robot identity.")
        binding = {k: ident[k] for k in ("tenant_id", "installation_id", "credential_generation")}
        previous = self.state.get("binding")
        if previous and any(previous[k] != binding[k] for k in ("tenant_id", "installation_id")):
            raise ValueError(
                "Installation changed; reconcile local applications before enabling this worker."
            )
        # Generation fences admissions, not ownership of existing Docker objects.
        # Retain the original owner labels/prefix across credential replacement.
        binding = previous or binding
        self.state["binding"] = binding
        self.save()
        unavailable = set()
        for app, config in self.config["applications"].items():
            try:
                if app not in self.runtimes:
                    self.runtimes[app] = self.runtime_factory(self.root / app, app, config, binding)
                self.runtimes[app].model_download = getattr(self.channel, "model_download", None)
                self.runtimes[app].recover()
                inventory = self.runtimes[app].inventory()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                unavailable.add(app)
                log.warning("Application recovery unavailable; preserving its journal.")
                continue
            try:
                self.channel.request(
                    "POST", "inventory", {"application": app, "inventory": inventory}
                )
            except httpx.HTTPError:
                unavailable.add(app)
                log.warning(
                    "Application inventory unavailable; other applications continue reconciliation."
                )
        for job in response["jobs"]:
            try:
                self._job(job, response, unavailable)
            except (
                httpx.HTTPError,
                OSError,
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
                subprocess.SubprocessError,
            ):
                runtime = self.runtimes.get(job.get("application"))
                if runtime is not None:
                    try:
                        runtime.discard_staged()
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                        log.warning("Application staging cleanup deferred; journal retained.")
                log.warning("Application attempt unavailable; other jobs continue.")

    def _job(self, job: dict, response: dict, unavailable: set) -> None:  # noqa: C901, PLR0912, PLR0915 -- existing per-job journal/effect state machine
        """Reconcile one job; transport failures must not starve other applications."""
        app = job["application"]
        if app in unavailable:
            return
        runtime = self.runtimes.get(app)
        if runtime is None:
            self.observe(job, "rejected", None, "Application is not locally configured.")
            return
        attempt = self.state["attempts"].setdefault(job["target_id"], {"sequence": job["sequence"]})
        self.flush(attempt)
        if job["target_id"] in self._awaiting_admission and attempt.get("admitted"):
            attempt["started"] = False
        if (
            job["target_id"] not in self._awaiting_admission
            and attempt.get("admitted")
            and not attempt.get("started")
        ):
            # Old journals may predate admission-intent fencing. Do not replay
            # their activation after a restart or a lost acknowledgment.
            attempt["started"] = True
            self.save()
        current, healthy = runtime.current()
        if job.get("admitted_at") and not attempt.get("admitted"):
            # The server admitted this target but its local admission journal
            # is absent. Observe/recover it; never start a second activation.
            attempt.update(admitted=True, started=True)
            self.save()
        if job["status"] in ("failed", "rejected", "rolled_back"):
            self.observe(
                job,
                "failed"
                if job["status"] == "rolled_back" and (not healthy or current != job["previous"])
                else job["status"],
                current,
                "Attempt finished unsuccessfully; start a new rollout to retry.",
            )
            return
        if current == job["desired"] and (
            healthy or not job.get("rollback_of") or attempt.get("started")
        ):
            if not job.get("admitted_at") and not attempt.get("admitted"):
                # An already-running identical pair is a no-op, but still
                # needs current server admission before satisfying a pilot.
                self.observe(job, "applying", current)
            self.observe(
                job,
                "healthy" if healthy else "active",
                current,
                health="Container HEALTHCHECK passed." if healthy else "",
            )
            return
        if attempt.get("started"):
            # A previous tick may have died inside activation. Runtime recovery
            # ran before inventory; never blindly reapply an interrupted job.
            status = (
                "rolled_back"
                if healthy and current == job["previous"] and attempt.get("admitted")
                else "failed"
            )
            self.observe(
                job,
                status,
                current,
                "Previous attempt failed or was interrupted; start a new rollout to retry.",
            )
            return
        try:
            if timestamp(job["expires_at"]) <= timestamp(response["server_time"]):
                raise ValueError("Activation admission expired.")
            if contract.digest(runtime.inventory()) != job["expected_inventory"]:
                raise ValueError("Robot state changed since preview; create a new rollout.")
            if contract.digest(contract.validate_state(job["desired"])) != job["desired_digest"]:
                raise ValueError("Desired software/model pair checksum is invalid.")
            if (
                job["spec"]["runtime"] != runtime.inventory()["runtime"]
                or runtime.platform not in job["spec"]["platforms"]
            ):
                raise ValueError("Runtime or platform is incompatible.")
            # A current, valid activation never waits on a trial: preempt it, then proceed.
            self.before_activation()
            if not attempt.get("admitted"):
                self.observe(job, "verifying", current)
            prepared = runtime.prepare(job["desired"], job["target_id"])
            # Recheck current state and server authorization after downloads,
            # immediately before any application stop/start effects.
            if contract.digest(runtime.inventory()) != job["expected_inventory"]:
                raise ValueError("Robot readiness or running state changed while staging.")
            self.channel.request(
                "POST", "inventory", {"application": app, "inventory": runtime.inventory()}
            )
            if not attempt.get("admitted"):
                self.observe(job, "applying", current)
            else:
                # Restaging after an acknowledged outbox replay can take time.
                # Read authoritative time and the still-current assignment again.
                fresh = self.channel.request("GET", "next")
                assigned = next(
                    (item for item in fresh["jobs"] if item["target_id"] == job["target_id"]),
                    None,
                )
                if (
                    fresh["identity"] != response["identity"]
                    or assigned is None
                    or assigned["desired_digest"] != job["desired_digest"]
                    or assigned["status"] != "applying"
                    or assigned.get("admission_authorized") is not True
                    or timestamp(assigned["expires_at"]) <= timestamp(fresh["server_time"])
                ):
                    raise ValueError("Activation admission expired or changed during staging.")
            attempt["started"] = True
            self.save()
            self._awaiting_admission.discard(job["target_id"])
            runtime.activate(prepared, recovery=bool(job.get("rollback_of")))
        except (
            OSError,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
        ) as exc:
            if hasattr(runtime, "discard_staged"):
                runtime.discard_staged()
            attempt["started"] = True
            self.save()
            current, healthy = runtime.current()
            status = (
                "rolled_back"
                if healthy and current == job["previous"] and attempt.get("admitted")
                else "failed"
            )
            self.channel.request(
                "POST", "inventory", {"application": app, "inventory": runtime.inventory()}
            )
            detail = type(exc).__name__ if isinstance(exc, subprocess.SubprocessError) else str(exc)
            self.observe(job, status, current, detail)
            return
        current, healthy = runtime.current()
        self.channel.request(
            "POST", "inventory", {"application": app, "inventory": runtime.inventory()}
        )
        self.observe(
            job,
            "healthy" if healthy else "active",
            current,
            health="Container HEALTHCHECK passed." if healthy else "",
        )


def start_trials(root: Path, profile: object, identity: Path | None = None) -> object:
    """Construct the opt-in trial executor and recover it before any request is made."""
    if profile is None:
        return None
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish.trials.executor import Executor

    if not settings.CAPTURE_OWNERSHIP_DIRECTORY:
        # The worker's delivery directory is not a persistent volume; keep stamps on state.
        settings.CAPTURE_OWNERSHIP_DIRECTORY = str(root / "capture-ownership")
    directory = identity.parent if identity is not None else None
    protected = (directory,) if directory is not None else ()
    executor = Executor(root / "trials", profile, protected=protected, identity_directory=directory)
    executor.recover()
    return executor


def main() -> None:
    """Run the optional worker; the existing telemetry/capture process is independent."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--identity", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--control-url")
    args = parser.parse_args()
    from bagel_mcp.settings import settings

    if not settings.FLEET_ENABLED:
        return
    config = json.loads(Path(args.config).read_text())
    from bagel_mcp.sink.publish.trials.profile import TrialProfile

    profile = TrialProfile.from_config(config)  # None unless trials are explicitly enabled
    if not isinstance(config.get("applications"), dict) or (
        not config["applications"] and profile is None
    ):
        raise ValueError("Configure at least one local application.")
    root = Path(args.state)
    root.mkdir(parents=True, exist_ok=True)
    with (root / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        trials = start_trials(root, profile, Path(args.identity))
        agent = Agent(root, Channel(args.identity, args.control_url), config)
        if trials is not None:
            agent.before_activation = trials.preempt
        while True:
            if trials is not None:
                try:
                    trials.tick()
                except Exception:  # a trial fault must not stop application reconciliation
                    log.warning("Trial step failed; the attempt is retained for recovery.")
            try:
                agent.tick()
            except (
                httpx.HTTPError,
                OSError,
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
                subprocess.SubprocessError,
            ):
                # Do not echo URLs, local secrets or server bodies. Current robot
                # applications keep running; failed authorization cannot admit work.
                log.warning(
                    "Application reconciliation unavailable; retaining current application state."
                )
            time.sleep(15)


if __name__ == "__main__":
    main()
