"""Restricted Docker application installer with a durable recovery journal.

Operator configuration owns registry allowlists, readiness and resource limits.
A remote release cannot grant devices, host mounts, capabilities or a shell.
External models are OCI images containing exactly /model/model.bin; that file
is checksummed and mounted read-only into the application at /opt/fleet-model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
import tarfile
import time
from collections.abc import Callable
from pathlib import Path
from threading import Timer
from typing import BinaryIO

from bagel_mcp.sink.publish.applications import contract
from bagel_mcp.sink.publish.delivery.main import atomic

MIN_REGISTRY_PREFIX = 3
DOCKER = shutil.which("docker") or "/usr/local/bin/docker"

RUNTIME = "docker-application-v1"


class ApplicationUnhealthyError(RuntimeError):
    """The daemon confirmed failed application health, rather than a transport error."""


class DockerRuntime:
    """Manage only application containers owned by this enrolled installation."""

    def __init__(
        self,
        root: Path | str,
        application: str,
        config: dict,
        binding: dict,
        run: Callable | None = None,
    ) -> None:
        """Bind local state to one installation and recover interrupted activation."""
        contract.identifier(application, "Application")
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.application, self.config, self.binding = application, config, binding
        prefixes = config.get("registry_prefixes")
        if (
            not isinstance(prefixes, list)
            or not prefixes
            or any(
                not isinstance(p, str) or not p.endswith("/") or len(p) < MIN_REGISTRY_PREFIX
                for p in prefixes
            )
        ):
            raise ValueError("Configure explicit registry/repository prefixes ending in /.")
        if not isinstance(config.get("ready_file"), str):
            raise ValueError("A local readiness file is required.")
        self.path = self.root / "runtime.json"
        self.state = (
            json.loads(self.path.read_text()) if self.path.exists() else {"binding": binding}
        )
        if self.state["binding"] != binding:
            raise ValueError(
                "Installation identity changed; reconcile local applications before continuing."
            )
        self.model_download = None
        self.run = run or self._run
        self.prefix = "bagel-app-" + contract.digest(binding)[:12] + "-" + application
        self.platform = (
            self.run(["info", "--format", "{{.OSType}}/{{.Architecture}}"])
            .decode()
            .strip()
            .replace("/aarch64", "/arm64")
            .replace("/x86_64", "/amd64")
        )
        self.recover()

    @staticmethod
    def _run(args: list[str], timeout: int = 300) -> bytes:
        try:
            result = subprocess.run(  # noqa: S603 -- fixed Docker CLI, validated argv, no shell
                [DOCKER, *args], capture_output=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Docker operation timed out: " + args[0]) from exc
        if result.returncode:
            # Docker stderr can include registry URLs/credentials. Keep it local
            # and out of fleet reports; report only the operation that failed.
            raise RuntimeError("Docker operation failed: " + args[0])
        return result.stdout

    def save(self) -> None:
        """Flush the recovery journal to disk."""
        atomic(self.path, self.state)

    def inspect(self, name: str) -> dict | None:
        """Inspect a managed container without changing it."""
        names = (
            self.run(["container", "ls", "--all", "--format", "{{.Names}}"]).decode().splitlines()
        )
        if name not in names:
            return None
        # Only a successful daemon listing can establish absence. A timeout or
        # inspection failure must retain the journal for the next recovery.
        return json.loads(self.run(["container", "inspect", name]))[0]

    def ready(self) -> bool:
        """Read the operator-owned activation readiness signal."""
        path = Path(self.config["ready_file"])
        return path.is_file() and path.read_text().strip() == "ready"

    def current(self) -> tuple[dict | None, bool]:
        """Report the inspected running pair and container health."""
        active = self.state.get("active")
        if not active:
            return None, False
        inspected = self.inspect(active["container"])
        if (
            not inspected
            or not inspected["State"]["Running"]
            or inspected["Config"]["Labels"].get("bagel.release") != contract.digest(active["pair"])
            or inspected["Config"]["Image"] != active["pair"]["software"]["image"]
        ):
            return None, False
        healthy = (
            inspected["State"]["Running"]
            and inspected["State"].get("Health", {}).get("Status") == "healthy"
        )
        return active["pair"], bool(healthy)

    def inventory(self) -> dict:
        """Describe installer capability and current application state."""
        pair, healthy = self.current()
        return {
            "runtime": RUNTIME,
            "platform": self.platform,
            "ready": self.ready(),
            "healthy": healthy,
            "current": pair,
            "capabilities": ["fleet-model-v1"],
        }

    def allowed(self, image: str) -> None:
        """Enforce immutable image references and local registry allowlists."""
        if (
            not isinstance(image, str)
            or not contract.IMAGE.fullmatch(image)
            or not any(image.startswith(p) for p in self.config["registry_prefixes"])
        ):
            raise ValueError(
                "Artifact must have an immutable digest in a locally approved registry/repository."
            )

    def pull(self, image: str) -> dict:
        """Download the platform image and verify its registry digest."""
        self.allowed(image)
        self.run(["pull", "--platform", self.platform, image], timeout=900)
        inspected = json.loads(self.run(["image", "inspect", image]))[0]
        sha = image.split("@")[1]
        if not any(ref.endswith("@" + sha) for ref in inspected.get("RepoDigests", [])):
            raise ValueError("Downloaded image digest could not be verified.")
        return inspected

    def prepare(self, pair: dict, target_id: str) -> dict:
        """Stage verified artifacts without interrupting the current application."""
        contract.validate_state(pair)
        self.discard_staged()
        if self.state.get("staged"):
            raise ValueError("Unverified staging resources require operator reconciliation.")
        inspected = self.pull(pair["software"]["image"])
        check = inspected.get("Config", {}).get("Healthcheck", {}).get("Test", [])
        if not check or check[0] == "NONE":
            raise ValueError("Application image requires a HEALTHCHECK before fleet deployment.")
        model = pair["model"]
        volume = None
        if model and model["uri"].startswith("fleet://models/"):
            from bagel_mcp.sink.publish.applications.artifacts import stage

            volume = stage(self, model, target_id, pair["software"]["image"])
        elif model:
            if not model["uri"].startswith("oci://"):
                raise ValueError(
                    "This installer accepts models as OCI images containing /model/model.bin."
                )
            volume = self._stage_oci(model, target_id)
        name = self.prefix + "-" + contract.digest(target_id)[:16]
        return {"container": name, "pair": pair, "volume": volume}

    def _stage_oci(self, model: dict, target_id: str) -> str:
        """Journal target-specific model staging before creating Docker resources."""
        if model.get("entrypoint", "model.bin") != "model.bin":
            raise ValueError("OCI models require the verified model.bin entrypoint.")
        image = model["uri"][6:]
        self.pull(image)
        volume = self.prefix + "-model-" + contract.digest(target_id)[:20]
        seed = volume + "-seed"
        names = self.run(["volume", "ls", "--format", "{{.Name}}"]).decode().splitlines()
        if volume in names or self.inspect(seed):
            raise ValueError("Unexpected existing resources for model staging.")
        self.state["staged"] = {"volume": volume, "seed": seed}
        self.save()
        try:
            self.run(
                [
                    "volume",
                    "create",
                    "--label",
                    "bagel.owner=" + contract.digest(self.binding),
                    volume,
                ]
            )
            self.verify_volume_owner(volume)
            self.run(
                [
                    "create",
                    "--name",
                    seed,
                    "--label",
                    "bagel.owner=" + contract.digest(self.binding),
                    "--network",
                    "none",
                    "--mount",
                    f"type=volume,src={volume},dst=/model",
                    image,
                    "/never-executed",
                ]
            )
            if self.model_digest(seed) != model["sha256"]:
                raise ValueError("Model artifact checksum mismatch.")
            self.run(["rm", seed])
        except Exception:
            self.discard_staged()
            raise
        return volume

    def verify_volume_owner(self, volume: str) -> None:
        """Refuse a name collision before attaching or writing model storage."""
        info = json.loads(self.run(["volume", "inspect", volume]))[0]
        if (info.get("Labels") or {}).get("bagel.owner") != contract.digest(self.binding):
            raise ValueError("Model volume ownership mismatch.")

    @staticmethod
    def copy_model(archive: BinaryIO, seed: str) -> None:
        """Copy a sanitized archive into an unstarted container's model volume."""
        try:
            result = subprocess.run(  # noqa: S603 -- fixed Docker CLI and generated container name
                [DOCKER, "cp", "-", seed + ":/model"],
                stdin=archive,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=300,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Model staging timed out.") from None
        if result.returncode:
            raise RuntimeError("Could not stage the model artifact.")

    def model_digest(self, seed: str) -> str:
        """Hash one bounded model file without extracting archive paths."""
        process = subprocess.Popen(  # noqa: S603 -- fixed CLI and locally generated container name
            [DOCKER, "cp", seed + ":/model/.", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        timer = Timer(self.config.get("model_read_timeout_seconds", 120), process.kill)
        timer.start()
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                member = archive.next()
                if (
                    member is not None
                    and member.isdir()
                    and member.name.rstrip("/") in (".", "model")
                ):
                    member = archive.next()
                if (
                    member is None
                    or not member.isfile()
                    or member.name.removeprefix("./") != "model.bin"
                    or member.size > self.config.get("model_max_bytes", 536870912)
                ):
                    raise ValueError(
                        "Model must be a regular file within the configured size limit."
                    )
                sha = hashlib.sha256()
                reader = archive.extractfile(member)
                while chunk := reader.read(1024 * 1024):
                    sha.update(chunk)
                if archive.next() is not None:
                    raise ValueError("Expected exactly one model file.")
            if process.wait(timeout=30):
                raise RuntimeError("Could not read the model artifact.")
            return sha.hexdigest()
        except (tarfile.TarError, OSError) as exc:
            raise RuntimeError("Could not read the model artifact.") from exc
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()

    def wait_healthy(self, name: str) -> None:
        """Wait for an actual Docker health check or raise on failure."""
        deadline = time.monotonic() + self.config.get("health_timeout_seconds", 120)
        while time.monotonic() < deadline:
            current = self.inspect(name)
            if not current or not current["State"]["Running"]:
                raise ApplicationUnhealthyError("Application exited during activation.")
            status = current["State"].get("Health", {}).get("Status")
            if status == "healthy":
                return
            if status == "unhealthy":
                raise ApplicationUnhealthyError("Application health check failed.")
            time.sleep(1)
        raise ApplicationUnhealthyError("Application health check timed out.")

    def activate(self, prepared: dict, *, recovery: bool = False) -> None:
        """Activate a staged pair and recover the prior container on failure."""
        if not self.ready():
            raise ValueError("Robot is no longer ready for activation.")
        displaced = self.state.get("active")
        previous = displaced
        if previous and not self.current()[1]:
            if not recovery:
                raise ValueError("Current application is unhealthy; reconcile it before an update.")
            previous = None
        if self.inspect(prepared["container"]):
            raise ValueError("Unexpected existing container for this attempt.")
        self.state["transition"] = {"previous": previous, "displaced": displaced, "next": prepared}
        self.save()  # Durable intent precedes stopping or creating containers.
        try:
            args = [
                "create",
                "--name",
                prepared["container"],
                "--label",
                "bagel.release=" + contract.digest(prepared["pair"]),
                "--label",
                "bagel.owner=" + contract.digest(self.binding),
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "256",
                "--memory",
                str(self.config.get("memory_bytes", 1073741824)),
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=67108864",  # noqa: S108 -- isolated container tmpfs
                "--restart",
                "unless-stopped",
            ]
            if prepared["volume"]:
                args += [
                    "--mount",
                    f"type=volume,src={prepared['volume']},dst=/opt/fleet-model,readonly",
                    "--env",
                    "FLEET_MODEL_PATH=/opt/fleet-model/"
                    + prepared["pair"]["model"].get("entrypoint", "model.bin"),
                    "--env",
                    "FLEET_MODEL_DIR=/opt/fleet-model",
                ]
            args += [prepared["pair"]["software"]["image"]]
            self.run(args)
            if not self.ready():
                raise ValueError("Robot is no longer ready for activation.")
            if displaced and self.inspect(displaced["container"]):
                self.run(["stop", "--time", "20", displaced["container"]])
            if not self.ready():
                raise ValueError("Robot is no longer ready for activation.")
            self.run(["start", prepared["container"]])
            self.wait_healthy(prepared["container"])
            self._commit_activation(prepared, previous)
        except Exception:
            self.recover()
            raise
        self.cleanup_retired()

    def _commit_activation(self, prepared: dict, previous: dict | None) -> None:
        """Journal obsolete ownership atomically with the new rollback pair."""
        committed = {**self.state, "active": prepared, "previous": previous}
        committed.pop("transition")
        committed.pop("staged", None)
        for retired in (
            self.state.get("previous"),
            self.state.get("transition", {}).get("displaced"),
        ):
            if retired and retired["container"] not in {
                prepared["container"],
                (previous or {}).get("container"),
                *(item["container"] for item in committed.get("retired", [])),
            }:
                committed["retired"] = [*committed.get("retired", []), retired]
        atomic(self.path, committed)
        self.state = committed

    def cleanup_retired(self) -> None:
        """Reclaim journaled superseded pairs only; keep active and one rollback pair."""
        if self.state.get("transition"):
            return
        preserved = [self.state.get(key) for key in ("active", "previous")]
        keep_containers = {item["container"] for item in preserved if item}
        keep_volumes = {item.get("volume") for item in preserved if item}
        for item in list(self.state.get("retired", [])):
            name, volume = item["container"], item.get("volume")
            if name in keep_containers or not name.startswith(self.prefix + "-"):
                continue
            try:
                container = self.inspect(name)
                if container:
                    if container["State"]["Running"] or (
                        container["Config"].get("Labels") or {}
                    ).get("bagel.owner") != contract.digest(self.binding):
                        continue
                    self.run(["rm", name])  # Never force-remove a running container.
                if not self._reclaim_retired_volume(volume, keep_volumes):
                    continue
                cleaned = {**self.state, "retired": [r for r in self.state["retired"] if r != item]}
                atomic(self.path, cleaned)
                self.state = cleaned
            except (RuntimeError, OSError):
                # Cleanup cannot turn a committed, healthy activation into rollback.
                logging.warning(
                    "Superseded application cleanup deferred; ownership journal retained."
                )

    def _reclaim_retired_volume(self, volume: str | None, preserved: set) -> bool:
        if not volume or volume in preserved:
            return True
        if not volume.startswith(self.prefix + "-model-"):
            return False
        names = self.run(["volume", "ls", "--format", "{{.Name}}"]).decode().splitlines()
        if volume not in names:
            return True
        info = json.loads(self.run(["volume", "inspect", volume]))[0]
        if (info.get("Labels") or {}).get("bagel.owner") != contract.digest(self.binding):
            return False  # Legacy/unlabelled storage requires operator reconciliation.
        self.run(["volume", "rm", volume])  # Docker refuses attached storage.
        return True

    def recover(self) -> None:
        """Restore the prior container after interrupted activation without guessing success."""
        transition = self.state.get("transition")
        if not transition:
            self.discard_staged()
            self.cleanup_retired()
            return
        new = transition["next"]["container"]
        candidate = self.inspect(new)
        if candidate:
            labels = candidate.get("Config", {}).get("Labels") or {}
            if (
                labels.get("bagel.owner") != contract.digest(self.binding)
                or labels.get("bagel.release") != contract.digest(transition["next"]["pair"])
                or new
                in {
                    item["container"]
                    for item in (transition.get("previous"), transition.get("displaced"))
                    if item
                }
            ):
                raise ValueError(
                    "Recovery candidate ownership collision; retained for reconciliation."
                )
            if candidate["State"]["Running"]:
                self.run(["stop", "--time", "20", new])
            self.run(["rm", new])
        previous = transition["previous"]
        displaced = transition.get("displaced", self.state.get("active"))
        previous = self._restore_previous(previous)
        if not previous and displaced:
            if not self.ready():
                raise ValueError("Recovery is waiting for local readiness.")
            inspected = self.inspect(displaced["container"])
            if inspected and inspected["State"]["Running"]:
                self.run(["stop", "--time", "20", displaced["container"]])
        recovered = {**self.state, "active": previous, "recovered": True}
        recovered.pop("transition")
        atomic(self.path, recovered)
        self.state = recovered
        self.discard_staged()

    def discard_staged(self) -> None:
        """Reclaim an abandoned candidate, preserving active and rollback storage."""
        staged = self.state.get("staged")
        if not staged or self.state.get("transition"):
            return
        preserved = [self.state.get(key) for key in ("active", "previous")]
        if not any(item and item.get("volume") == staged["volume"] for item in preserved):
            if not staged["seed"].startswith(self.prefix + "-model-"):
                self.retain_unverified_staging(staged)
                return
            seed = self.inspect(staged["seed"])
            if seed:
                labels = seed["Config"].get("Labels") or {}
                if seed["State"]["Running"] or labels.get("bagel.owner") != contract.digest(
                    self.binding
                ):
                    self.retain_unverified_staging(staged)
                    return
                self.run(["rm", staged["seed"]])
            if not self._reclaim_retired_volume(staged["volume"], set()):
                self.retain_unverified_staging(staged)
                return
        cleaned = {**self.state}
        cleaned.pop("staged")
        atomic(self.path, cleaned)
        self.state = cleaned

    def retain_unverified_staging(self, staged: dict) -> None:
        """Keep legacy/foreign resources for operators without blocking new targets."""
        retained = [*self.state.get("retained_staging", []), staged]
        cleaned = {**self.state, "retained_staging": retained}
        cleaned.pop("staged", None)
        atomic(self.path, cleaned)
        self.state = cleaned
        logging.warning("Unverified model staging retained for operator reconciliation.")

    def _restore_previous(self, previous: dict | None) -> dict | None:
        """Restore a confirmed fallback, distinguishing failed health from daemon failure."""
        if not previous or not self.inspect(previous["container"]):
            return None
        if not self.ready():
            raise ValueError("Recovery is waiting for local readiness.")
        self.run(["start", previous["container"]])
        try:
            self.wait_healthy(previous["container"])
        except ApplicationUnhealthyError:
            # Reconcile the failed process before clearing intent. Docker
            # transport errors propagate instead, preserving the journal.
            return None
        return previous
