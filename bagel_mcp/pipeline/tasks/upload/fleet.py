"""Upload pipeline artifacts to the currently paired fleet workspace."""

import fcntl
import hashlib
import json
import logging
import pathlib

from bagel_mcp.di import module
from bagel_mcp.pipeline.tasks.upload import base
from bagel_mcp.settings import settings
from bagel_mcp.sink.publish.delivery.main import atomic
from bagel_mcp.sink.publish.uploads import RequestTooLargeError, UploadClient, manifest_for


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
        self._provenance = {**(provenance or {}), "run_id": run_id, "origin": origin}

    def _connect(self) -> UploadClient:
        return UploadClient(self._identity_directory)

    def execute(self, asof_seconds: float, lookback: object | None) -> None:
        """Upload only captures recorded under this installation; retain all others."""
        from bagel_mcp.sink.publish import capture_metadata, require_fleet

        require_fleet()

        quarantined, uploaded, refused = 0, 0, 0
        from bagel_mcp.provenance.counters import Counters

        # Request sizes and oversize refusals land in the same persisted counters
        # the capture worker reports (this artifact directory's _runs).
        counters = Counters.for_artifacts(settings.ARTIFACT_DIRECTORY)
        current = capture_metadata.current_owner()
        for path, key in self._source_files():
            if any(
                path.resolve().is_relative_to(root.resolve())
                for root in (
                    capture_metadata.directory(),
                    pathlib.Path(settings.ARTIFACT_DIRECTORY) / "fleet-upload-owners",
                )
            ):
                continue
            try:
                opened = path.open("rb")
            except OSError:
                quarantined += 1
                continue
            with opened as source:
                owner = capture_metadata.recorded_owner(path, source)
                if owner is None or owner != current:
                    quarantined += 1
                    continue
                # Receipt identity separates reused run names across installations.
                receipt_key = hashlib.sha256(
                    json.dumps([owner, self._provenance["run_id"]], sort_keys=True).encode()
                ).hexdigest()
                root = capture_metadata.directory() / "runs"
                root.mkdir(parents=True, exist_ok=True)
                with (root / (receipt_key + ".lock")).open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    receipt = root / (receipt_key + ".json")
                    expected = {"owner": owner, "run_id": self._provenance["run_id"]}
                    if receipt.exists():
                        if json.loads(receipt.read_text()) != expected:
                            raise ValueError("Upload run receipt ownership mismatch.")
                    else:
                        atomic(receipt, expected)
                try:
                    UploadClient(self._identity_directory, owner, counters.observe_request).upload(
                        path, manifest_for(path, key, self._provenance, source), source=source
                    )
                except RequestTooLargeError as error:
                    # Refused locally before any network I/O; the file stays local.
                    refused += 1
                    logging.warning("Fleet upload refused (%s): %s", error.code, error)
                    continue
            uploaded += 1
        self.quarantined = quarantined
        self.refused = refused
        logging.info(
            "Fleet uploads: %d uploaded, %d quarantined locally "
            "(unstamped or different installation), %d refused as request_oversize",
            uploaded,
            quarantined,
            refused,
        )

    def _destination(self) -> str:
        return "fleet://paired-workspace"

    def _remote_matches(self, client: object, local_file: pathlib.Path, key: str) -> bool:
        return False  # The authorization/confirmation exchange is idempotent.

    def _upload_file(self, client: UploadClient, local_file: pathlib.Path, key: str) -> None:
        client.upload(local_file, manifest_for(local_file, key, self._provenance))


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = UploadFilesToFleet
