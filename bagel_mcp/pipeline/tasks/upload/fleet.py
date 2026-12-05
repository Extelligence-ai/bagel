"""Upload pipeline artifacts to the currently paired fleet workspace."""

import fcntl
import hashlib
import json
import pathlib

from bagel_mcp.di import module
from bagel_mcp.pipeline.tasks.upload import base
from bagel_mcp.settings import settings
from bagel_mcp.sink.publish.delivery.main import atomic
from bagel_mcp.sink.publish.identity import load_identity
from bagel_mcp.sink.publish.uploads import UploadClient, manifest_for


class UploadFilesToFleet(base.UploadFilesTask):
    """Upload to the paired organization with run and clip provenance attached."""

    def __init__(
        self, source: str, run_id: str, origin: str, provenance: dict | None = None
    ) -> None:
        """Select files and their run; the device identity determines ownership.

        provenance accepts build_id, vcs_ref, capture times, trigger information,
        pipeline revision, and anomaly_labels (event records with time windows).
        Retries use the same content and manifest, including after a lost reply.
        The source files remain local on any failure so the pipeline can retry.
        """
        super().__init__(source=source, skip_existing=False)
        self._identity_directory = pathlib.Path(settings.FLEET_IDENTITY_DIRECTORY)
        self._receipt_root = pathlib.Path(settings.ARTIFACT_DIRECTORY) / "fleet-upload-owners"
        self._provenance = {**(provenance or {}), "run_id": run_id, "origin": origin}

    def _connect(self) -> UploadClient:
        # Bind on first execution, not pipeline construction. Keep the receipt
        # outside identity storage so unenrollment cannot reassign an old run.
        self._receipt_root.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(self._provenance["run_id"].encode()).hexdigest()
        receipt = self._receipt_root / (key + ".json")
        with (self._receipt_root / (key + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if receipt.exists():
                owner = json.loads(receipt.read_text())
            else:
                identity = load_identity(self._identity_directory)
                owner = {"tenant_id": identity.tenant, "robot_id": identity.robot_id}
                atomic(receipt, owner)
        return UploadClient(self._identity_directory, owner)

    def _destination(self) -> str:
        return "fleet://paired-workspace"

    def _remote_matches(self, client: object, local_file: pathlib.Path, key: str) -> bool:
        return False  # The authorization/confirmation exchange is idempotent.

    def _upload_file(self, client: UploadClient, local_file: pathlib.Path, key: str) -> None:
        client.upload(local_file, manifest_for(local_file, key, self._provenance))


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = UploadFilesToFleet
