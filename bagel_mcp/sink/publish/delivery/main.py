"""mTLS polling, durable device journal and Bagel activation supervision."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import logging
import re
import signal
import ssl
import threading
import time
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml

from bagel_mcp.provenance.atomic import atomic_write as atomic
from bagel_mcp.sink.publish.delivery import contract
from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime, RuntimeFailureError

MAX_POLL_SECONDS = 60

log = logging.getLogger("fleet-agent")


class SupersededError(Exception):
    """The server refused the report; reconciliation must precede any effect."""


def timestamp(value: str) -> datetime:
    """Parse an aware wire timestamp, including RFC3339 Z on Python 3.10."""
    if not isinstance(value, str):
        raise ValueError("Timestamp must be a timezone-aware string.")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")
    return parsed


class Channel:
    """Authenticated control transport using the existing fleet identity."""

    def __init__(self, identity: Path | str, url: str | None = None) -> None:
        """Initialize local state and the collaborators owned by this instance."""
        self.identity = Path(identity)
        self.url = url

    def config(self) -> tuple[dict, str, ssl.SSLContext]:
        """Reload the enrolled certificate pointers and verified HTTPS context."""
        identity = yaml.safe_load(self.identity.read_text())
        url = (self.url or identity.get("renew_url") or "").rstrip("/")
        parsed = urlparse(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Control requires an HTTPS base URL without embedded credentials.")
        root = self.identity.parent.resolve()
        paths = []
        for name, default in [
            ("ca_file", "ca.crt"),
            ("cert_file", "robot.crt"),
            ("key_file", "robot.key"),
        ]:
            path = (root / identity.get(name, default)).resolve()
            if not path.is_relative_to(root):
                raise ValueError("Identity files must remain inside the identity directory.")
            paths.append(str(path))
        context = ssl.create_default_context(cafile=paths[0])
        context.load_cert_chain(paths[1], paths[2])
        return identity, url, context

    def request(  # noqa: PLR0913 -- one bounded exchange on either channel
        self,
        method: str,
        route: str,
        body: dict | None = None,
        timeout: float = 10,
        prefix: str = "control",
        params: dict | None = None,
    ) -> dict:
        """Exchange one bounded request (control or desired) on the current certificate."""
        if prefix not in ("control", "desired"):
            raise ValueError("Unknown fleet channel.")
        _, url, context = self.config()  # reload renewed certificates on each call
        with httpx.Client(verify=context, trust_env=False, timeout=timeout) as client:
            response = client.request(
                method,
                f"{url}/v1/{prefix}/{route}",
                json=body,
                params=params,
                headers={"X-Capture-Protocol": "2"},
            )
            response.raise_for_status()
            return response.json()

    def snapshot(self, timeout: float = 10) -> QueryChannel:
        """Pin the exact identity file and loaded TLS material under a short lock."""
        from bagel_mcp.sink.publish.identity import enrollment_lock

        with enrollment_lock(self.identity.parent, timeout=timeout):
            owner, fingerprint = query_identity(self.identity)
            _, url, context = self.config()
            return QueryChannel(self.identity, fingerprint, owner, url, context)

    def current_identity(self) -> tuple[str, str]:
        """Read the existing enrollment document through the fleet identity loader."""
        from bagel_mcp.sink.publish.identity import load_identity

        value = load_identity(self.identity.parent)
        return value.tenant, value.robot_id

    def installation(self) -> dict | None:
        """Tenant and installation of the local enrollment, or None if unknown."""
        from bagel_mcp.sink.publish.identity import load_identity

        try:
            value = load_identity(self.identity.parent)
        except Exception:
            return None
        installation = getattr(value, "installation_id", None)
        if not installation:
            return None
        return {"tenant_id": value.tenant, "installation_id": installation}


def query_identity(path: Path) -> tuple[dict, str]:
    """Fingerprint enrollment fields and TLS bytes, not renewal bookkeeping/YAML."""
    value = yaml.safe_load(path.read_text())
    owner = {
        "tenant_id": value.get("tenant"),
        "robot_id": value.get("robot_id"),
        "installation_id": value.get("installation_id"),
    }
    if not all(isinstance(v, str) and v for v in owner.values()):
        raise ValueError("Query requires a known installation.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", owner["installation_id"]):
        raise ValueError("Query requires a valid installation.")
    root = path.parent.resolve()
    digest = hashlib.sha256(json.dumps(owner, sort_keys=True).encode())
    for name, default in (
        ("ca_file", "ca.crt"),
        ("cert_file", "robot.crt"),
        ("key_file", "robot.key"),
    ):
        file = (root / value.get(name, default)).resolve()
        if not file.is_relative_to(root):
            raise ValueError("Identity files must remain inside the identity directory.")
        digest.update(file.read_bytes())
    return owner, digest.hexdigest()


class QueryChannel:
    """Immutable query credentials; no enrollment lock held during network I/O."""

    def __init__(
        self, identity: Path, fingerprint: str, owner: dict, url: str, context: ssl.SSLContext
    ) -> None:
        """Retain immutable TLS context and the exact enrollment fingerprint."""
        self.identity, self.fingerprint, self.owner = identity, fingerprint, owner
        self.url, self.context = url, context

    def request(
        self, method: str, route: str, body: dict | None = None, timeout: float = 10
    ) -> dict:
        """Recheck owner/TLS then exchange within one cancellable total deadline."""
        from bagel_mcp.sink.publish.delivery.edge_query import QueryIdentityChangedError
        from bagel_mcp.sink.publish.identity import enrollment_lock

        deadline = time.monotonic() + timeout
        with enrollment_lock(self.identity.parent, timeout=max(0, timeout)):
            try:
                _, current = query_identity(self.identity)
            except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
                raise QueryIdentityChangedError("Query enrollment unavailable.") from exc
            if current != self.fingerprint:
                raise QueryIdentityChangedError("Query enrollment changed.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Query request deadline elapsed.")

        async def exchange() -> dict:
            async with httpx.AsyncClient(
                verify=self.context, trust_env=False, timeout=remaining
            ) as client:
                response = await client.request(
                    method,
                    self.url + "/v1/control/" + route,
                    json=body,
                    headers={"X-Capture-Protocol": "2"},
                )
                response.raise_for_status()
                return response.json()

        async def bounded() -> dict:
            return await asyncio.wait_for(exchange(), timeout=remaining)

        try:
            return asyncio.run(bounded())
        except asyncio.TimeoutError as exc:
            # Python 3.10 uses a distinct asyncio exception; callers catch built-in.
            raise TimeoutError("Query request deadline elapsed.") from exc


def record_upload_result(agent: Agent, result: dict) -> None:
    """Log refusals at once and carry the totals into the next report."""
    for key in ("refused", "requeued"):
        agent.uploads[key] += int(result.get(key, 0))
    if result.get("refused"):
        log.warning(
            "Fleet uploads refused locally this pass: %d (request_oversize; %d total since "
            "start). Receipts are kept as .oversize.",
            result["refused"],
            agent.uploads["refused"],
        )


class Agent:
    """Reconcile desired releases with durable local execution state."""

    def __init__(self, root: Path | str, channel: Channel, runtime: BagelRuntime) -> None:
        """Initialize local state and the collaborators owned by this instance."""
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "journal.json"
        self.channel, self.runtime = channel, runtime
        # Upload refusals seen by the supervisor's upload loop, reported in the
        # next observation (they need not wait for the next capture event).
        self.uploads = {"refused": 0, "requeued": 0}
        self.state = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {"sequence": 0, "seen_revision": 0}
        )

    def save(self) -> None:
        """Persist supervisor state before effects or acknowledgments."""
        atomic(self.path, self.state)

    def observe(self, job: dict, status: str, detail: str = "") -> None:
        """Journal and send a sequenced observation of the actual runtime."""
        self.state["sequence"] += 1
        self.state["pending_report"] = {
            "target_id": job["target_id"],
            "revision": job["revision"],
            "sequence": self.state["sequence"],
            "status": status,
            "observed_digest": self.runtime.digest,
            "detail": detail[:1000],
            "execution": self.runtime.execution,
            "uploads": dict(self.uploads),
        }
        self.save()
        self.flush()

    def flush(self) -> None:
        """Retry the pending report without changing its sequence or content."""
        body = self.state.get("pending_report")
        if not body:
            return
        try:
            self.channel.request("POST", "report", body)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != HTTPStatus.CONFLICT:
                raise
            # The authoritative head advanced; keep local execution history,
            # but never retry an acknowledgment against the wrong revision.
            self.state.pop("pending_report", None)
            self.save()
            raise SupersededError("Control revision changed; reconcile before activation.") from exc
        self.state.pop("pending_report", None)
        self.save()

    def _matches(self, job: dict) -> bool:
        tenant, robot = self.channel.current_identity()
        return job.get("tenant_id") == tenant and job.get("robot_id") == robot

    def restore(self) -> None:
        """Restore only the last durable active release."""
        job = self.state.get("active")
        if (
            job
            and job.get("operation", "activate") == "activate"
            and not self.state.get("credential_denied")
            and self._matches(job)
            and contract.digest(contract.validate(job["spec"])) == job["digest"]
        ):
            response = self.channel.request("GET", "next")
            ident = response["identity"]
            if (
                (ident["tenant_id"], ident["robot_id"]) != self.channel.current_identity()
                or ident["installation_id"] != job["installation_id"]
                or (response.get("job") or {}).get("operation") == "stop"
            ):
                return
            self.runtime.restore(job)

    def deny(self) -> None:
        """Stop execution and retain credential denial across restarts."""
        self.runtime.stop()
        self.state["credential_denied"] = True
        self.save()

    def report_inventory(self) -> None:
        """Keep inventory outages from blocking stop commands or report retries."""
        try:
            self.channel.request("POST", "inventory", self.runtime.inventory())
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == HTTPStatus.FORBIDDEN:
                raise
            log.warning("Capture inventory refused: HTTP %s", exc.response.status_code)
        except httpx.RequestError as exc:
            log.warning("Capture inventory unavailable: %s", type(exc).__name__)

    def tick(self) -> None:  # noqa: C901, PLR0911, PLR0912, PLR0915 -- ordered journal/effect state machine
        """Reconcile one authoritative desired revision before activation."""
        response = self.channel.request("GET", "next")
        ident, job = response["identity"], response["job"]
        tenant, robot = self.channel.current_identity()
        if (ident["tenant_id"], ident["robot_id"]) != (tenant, robot):
            raise RuntimeFailureError("Control identity does not match the enrolled controller.")
        prior = self.state.get("installation_id")
        if prior and prior != ident["installation_id"]:
            self.runtime.stop()
            self.state = {"sequence": 0, "seen_revision": 0}
        self.state["installation_id"] = ident["installation_id"]
        self.state.pop("credential_denied", None)
        self.save()
        self.report_inventory()
        if not job:
            self.flush()
            return
        if (
            not self._matches(job)
            or job["installation_id"] != ident["installation_id"]
            or job["credential_generation"] != ident["credential_generation"]
        ):
            raise RuntimeFailureError("Job targets another installation or generation.")
        self.state["sequence"] = max(self.state["sequence"], job["last_sequence"])
        if job["revision"] < self.state["seen_revision"]:
            raise RuntimeFailureError("Refusing a stale desired revision.")
        self.flush()
        try:
            valid = (
                job.get("operation", "activate") in ("activate", "stop")
                and job["runtime"] == contract.RUNTIME
                and contract.digest(contract.validate(job["spec"])) == job["digest"]
            )
        except ValueError:
            valid = False
        if not valid:
            self.observe(job, "rejected", "Unsupported runtime or artifact digest mismatch.")
            return
        if job.get("operation") == "stop":
            # Admission is acknowledged before effects. Persist the stopped
            # desired state first so a crash cannot resurrect the old capture.
            if (
                self.state.get("active", {}).get("target_id") != job["target_id"]
                or self.runtime.digest is not None
            ):
                self.observe(job, "applying")
                self.state.update(active=job, desired=job, seen_revision=job["revision"])
                self.state.pop("failed_target", None)
                self.save()
                self.runtime.stop()
            self.observe(job, "stopped")
            return
        if (
            self.runtime.digest == job["digest"]
            and self.state.get("active", {}).get("target_id") == job["target_id"]
        ):
            self.state.update(active=job, desired=job, seen_revision=job["revision"])
            self.save()
            self.observe(job, "active")
            return
        if self.state.get("failed_target") == job["target_id"]:
            self.observe(
                job,
                "failed",
                "This attempt requires an explicit new deployment; "
                "previous pipeline may remain active.",
            )
            return
        self.state.update(desired=job, seen_revision=job["revision"])
        self.save()  # desired journal precedes every effect
        prepared = None
        try:
            now = timestamp(response["server_time"])
            expired = timestamp(job["expires_at"]) <= now
            known_active = self.state.get("active", {}).get("target_id") == job["target_id"]
            if expired and not known_active:
                self.observe(
                    job,
                    "rejected",
                    "Admission deadline expired; execution outcome is not inferred.",
                )
                self.state["failed_target"] = job["target_id"]
                self.save()
                return
            self.observe(job, "received")
            self.observe(job, "validating")
            prepared = self.runtime.prepare(job)
            # Reconcile after potentially slow topic discovery, before stopping
            # the working pipeline. Never activate a now-superseded target.
            latest = self.channel.request("GET", "next")
            if not latest["job"] or latest["job"]["target_id"] != job["target_id"]:
                prepared.discard_prepared()
                return
            if (
                timestamp(job["expires_at"]) <= timestamp(latest["server_time"])
                and not known_active
            ):
                raise ValueError("Admission deadline expired during preparation.")
            self.observe(job, "applying")
            self.runtime.activate(prepared)
            prepared = None
            self.state["active"] = job
            self.state.pop("failed_target", None)
            self.save()  # durable active state precedes acknowledgment
            self.observe(job, "active")
        except (ValueError, RuntimeFailureError) as exc:
            if prepared:
                prepared.discard_prepared()
            self.state["failed_target"] = job["target_id"]
            self.save()
            self.observe(job, "failed", str(exc))
        except Exception:
            if prepared:
                prepared.discard_prepared()
            raise


def reconcile_once(agent: Agent, runtime: BagelRuntime) -> None:
    """Retry recovery without preventing authoritative stop/replacement polling."""
    if runtime.digest is None:
        try:
            agent.restore()
        except Exception as exc:
            log.warning("Capture recovery unavailable: %s", type(exc).__name__)
    agent.tick()


def desired_tick(
    desired: object | None, root: Path, channel: Channel, runtime: BagelRuntime
) -> object | None:
    """Run one desired-state tick; its failures never reach the capture loop."""
    from bagel_mcp.sink.publish.delivery import desired as desired_state

    try:
        if desired is None:
            desired = desired_state.DesiredState(
                root,
                channel,
                channel.installation,
                appliers=desired_state.appliers_for(runtime),
            )
        desired_state.record_truncations(desired, runtime.take_truncations())
        if runtime.take_recorder_stale():
            desired.reapply()
        desired.tick()
    except Exception as exc:
        log.warning("Desired state unavailable: %s", type(exc).__name__)
    return desired


def desired_expire(desired: object | None) -> None:
    """Drop overlays whose deadline passed; called between ticks, never raises."""
    if desired is None:
        return
    try:
        desired.expire()
    except Exception as exc:
        log.warning("Desired state expiry unavailable: %s", type(exc).__name__)


def main() -> None:  # noqa: C901, PLR0915 -- bounded process lifecycle and recovery
    """Run the opt-in fleet capture process."""
    parser = argparse.ArgumentParser(
        description="Deliver approved fleet captures to a local Bagel runtime."
    )
    parser.add_argument("--identity", required=True)
    parser.add_argument("--sources", required=True)
    parser.add_argument("--state", required=True)
    parser.add_argument("--control-url")
    parser.add_argument("--poll-seconds", type=int, default=10)
    args = parser.parse_args()
    from bagel_mcp.sink.publish import require_fleet

    require_fleet()
    if not 1 <= args.poll_seconds <= MAX_POLL_SECONDS:
        parser.error("poll-seconds must be between 1 and 60")
    root = Path(args.state).resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock = (root / "agent.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    runtime = BagelRuntime(root / "releases", Path(args.sources).resolve())
    agent = Agent(root, Channel(args.identity, args.control_url), runtime)
    # Transfers run independently so a slow network never delays stop/revoke
    # reconciliation. Receipts belong to the supervisor, not a capture worker.
    from bagel_mcp.sink.publish.uploads import flush_pending

    upload_stop = threading.Event()

    def upload_loop() -> None:
        while not upload_stop.is_set():
            try:
                result = flush_pending(root / "releases", Path(args.identity).parent)
                record_upload_result(agent, result)
            except Exception as exc:
                log.warning("Fleet upload retry unavailable: %s", type(exc).__name__)
            upload_stop.wait(30)

    threading.Thread(target=upload_loop, daemon=True).start()
    # bagel.query.v1: answer fleet questions within their short deadline, on
    # their own thread so a slow capture reconcile never delays an answer.
    from bagel_mcp.sink.publish.delivery.edge_query import QueryLoop

    query_loop = QueryLoop(agent.channel, root, Path(args.sources).resolve())
    threading.Thread(target=query_loop.run, daemon=True).start()
    # fleet.desired.v1 rides the same loop and identity. Its failures never
    # deny or stop the managed capture.
    from bagel_mcp.sink.publish.delivery import desired as desired_state

    desired = None
    try:
        desired = desired_state.DesiredState(
            root,
            agent.channel,
            agent.channel.installation,
            appliers=desired_state.appliers_for(runtime),
        )
        desired.boot()  # last persisted document, without network
    except Exception as exc:  # never takes the managed capture down
        log.warning("Persisted desired state could not be applied: %s", type(exc).__name__)
    stopping = False

    def stop(*_: object) -> None:
        """Stop the owned worker and wait for termination."""
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        # Restore only the last committed active artifact; never an interrupted
        # pending activation. New desired state always requires an online pull.
        try:
            agent.restore()
        except Exception as exc:
            log.warning("Prior capture could not be restored: %s", type(exc).__name__)
        while not stopping:
            try:
                reconcile_once(agent, runtime)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == HTTPStatus.FORBIDDEN:
                    agent.deny()
                log.warning("Control request refused: HTTP %s", exc.response.status_code)
            except Exception as exc:
                from bagel_mcp.sink.publish import FleetNotEnrolledError

                if isinstance(exc, FleetNotEnrolledError | FileNotFoundError):
                    agent.deny()
                log.warning("Control reconciliation unavailable: %s", type(exc).__name__)
            desired = desired_tick(desired, root, agent.channel, runtime)
            for _ in range(args.poll_seconds * 5):
                if stopping:
                    break
                # Overlay deadlines are not tied to the poll interval.
                desired_expire(desired)
                time.sleep(0.2)
    finally:
        upload_stop.set()
        query_loop.stopping.set()
        runtime.stop()
        lock.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
