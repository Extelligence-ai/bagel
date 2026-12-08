"""Upload files through the paired fleet service without cloud access keys."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

# The fleet upload v1 signed-proof and receipt encoding is the same canonical JSON,
# re-exported as the same function object.
from bagel_mcp.provenance.canonical import canonical
from bagel_mcp.provenance.codes import REQUEST_OVERSIZE, ProvenanceError
from bagel_mcp.sink.publish.identity import _atomic_write, load_identity

log = logging.getLogger(__name__)


class _RedactStorageAuthorization(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if (
            record.name == "httpx"
            and str(record.msg).startswith("HTTP Request:")
            and isinstance(record.args, tuple)
            and len(record.args) > 1
        ):
            url = urlsplit(str(record.args[1]))
            if url.query and any(
                name in url.query.lower() for name in ("signature=", "credential=")
            ):
                safe = url._replace(query="redacted", fragment="").geturl()
                record.args = (record.args[0], safe, *record.args[2:])
        return True


_storage_log_filter = _RedactStorageAuthorization()


# The whole request body to the fleet service (proof envelope + payload) must stay
# under 8 KB: the gateway's WAF blocks larger bodies with an opaque 403. Refuse
# locally, strictly under both 8,000 and 8,192 bytes, before any network I/O.
MAX_REQUEST_BODY_BYTES = 8000


class RequestTooLargeError(ProvenanceError):
    """A fleet request body would reach the size limit; refused locally."""

    code = REQUEST_OVERSIZE


def request_body_bytes(url: str, body: dict) -> int:
    """Return the exact body size httpx sends for ``json=body`` (its own encoder)."""
    import httpx

    return len(httpx.Request("POST", url, json=body).content)


# An ECDSA P-256 DER signature is at most 72 bytes: 96 base64 characters.
MAX_SIGNATURE_B64 = 96


def measure_request(manifest: dict, certificate: str) -> dict:
    """Return the worst-case presign body size and canonical manifest size, offline.

    Used to measure real receipts without signing or sending anything: the
    timestamp is 10 digits and the signature is padded to its maximum length.
    """
    body = {
        "certificate": certificate,
        "timestamp": 9_999_999_999,
        "payload": manifest,
        "signature": "A" * MAX_SIGNATURE_B64,
    }
    return {
        "body_bytes": request_body_bytes("https://fleet.invalid/fleet/uploads/presigned", body),
        "manifest_canonical_bytes": len(canonical(manifest).encode()),
    }


class UploadClient:
    """Sign narrowly scoped requests with the existing enrolled device key."""

    def __init__(
        self,
        directory: Path,
        owner: dict | None = None,
        observe: Callable[[int, bool], None] | None = None,
    ) -> None:
        """Use the current identity pointers, including renewed certificates.

        ``observe(nbytes, refused)`` is told every request body size, for counters.
        """
        self.directory = Path(directory)
        self.owner = owner
        self.observe = observe
        # HTTPX logs full request URLs at INFO. The PUT query grants temporary
        # storage access and must never appear in ordinary robot logs.
        logging.getLogger("httpx").addFilter(_storage_log_filter)

    def request(self, operation: str, payload: dict) -> dict:
        """Authorize or confirm one immutable file through the enrollment origin."""
        import httpx
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        from bagel_mcp.sink.publish import require_fleet

        require_fleet()
        identity = load_identity(self.directory)
        expected = self.owner or {"tenant_id": identity.tenant, "robot_id": identity.robot_id}
        if "installation_id" in expected and (
            not expected["installation_id"]
            or expected["installation_id"] != getattr(identity, "installation_id", None)
        ):
            raise ValueError("Upload belongs to another installation; retained locally.")
        certificate = identity.cert_path.read_text()
        cert = x509.load_pem_x509_certificate(certificate.encode())
        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
        if cn != expected["tenant_id"] + "/" + expected["robot_id"]:
            raise ValueError("Upload belongs to another enrollment; retained locally.")
        # Check the actual certificate bytes used below, not just identity.yaml:
        # re-pairing can replace both files between reads. Renewal of the same
        # owner is allowed; a different owner never receives an old capture.
        self.owner = expected
        url = urlsplit(identity.enroll_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("Fleet uploads require a verified HTTPS enrollment origin.")
        if operation not in ("presigned", "confirm", "model-download"):
            raise ValueError("Unsupported fleet upload operation.")
        route = (
            "/fleet/model-artifacts/download"
            if operation == "model-download"
            else "/fleet/uploads/" + operation
        )
        timestamp = int(time.time())
        message = (
            "fleet-upload-v1\nPOST\n" + route + "\n" + str(timestamp) + "\n" + canonical(payload)
        ).encode()
        key = serialization.load_pem_private_key(identity.key_path.read_bytes(), password=None)
        body = {
            "certificate": certificate,
            "timestamp": timestamp,
            "payload": payload,
            "signature": base64.b64encode(key.sign(message, ec.ECDSA(hashes.SHA256()))).decode(),
        }
        endpoint = "https://" + url.netloc + route
        size = request_body_bytes(endpoint, body)
        refused = size >= MAX_REQUEST_BODY_BYTES
        if self.observe is not None:
            try:
                self.observe(size, refused)
            except Exception:
                log.warning("Fleet request size could not be counted.")
        if refused:
            raise RequestTooLargeError(
                f"Fleet {operation} request body is {size} bytes; the limit is "
                f"{MAX_REQUEST_BODY_BYTES}. Refused locally."
            )
        with httpx.Client(trust_env=False, timeout=30) as client:
            response = client.post(endpoint, json=body)
            # Do not include signed URLs or request bodies in operator logs.
            if response.is_error:
                raise RuntimeError(f"Fleet upload {operation} refused: HTTP {response.status_code}")
            return response.json()

    def upload(self, path: Path, manifest: dict, source: BinaryIO | None = None) -> dict:
        """Retry safely after lost PUT/confirm responses; S3 verifies the bytes."""
        import httpx

        grant = self.request("presigned", manifest)
        if not grant["confirmed"]:
            if urlsplit(grant["url"]).scheme != "https":
                raise ValueError("Fleet upload destination must use HTTPS.")
            with (
                path.open("rb") if source is None else contextlib.nullcontext(source) as stream,
                httpx.Client(trust_env=False, timeout=120) as client,
            ):
                stream.seek(0)
                response = client.put(
                    grant["url"],
                    content=stream,
                    headers={**grant["headers"], "Content-Length": str(manifest["size_bytes"])},
                )
                # A lost successful response leaves an immutable object. Confirm
                # its checksum instead of overwriting or making a second clip.
                if response.is_error and response.status_code != HTTPStatus.PRECONDITION_FAILED:
                    raise RuntimeError(f"Fleet file transfer refused: HTTP {response.status_code}")
        return self.request("confirm", {"upload_id": grant["upload_id"]})


def manifest_for(
    path: Path, filename: str, provenance: dict, source: BinaryIO | None = None
) -> dict:
    """Bind content, relative path, and capture provenance into one manifest."""
    from bagel_mcp.sink.publish.capture_metadata import fingerprint

    if source is None:
        with path.open("rb") as opened:
            return manifest_for(path, filename, provenance, opened)
    sha = fingerprint(path, source)
    source.seek(0, 2)
    size = source.tell()
    source.seek(0)
    return {**provenance, "filename": filename, "sha256": sha, "size_bytes": size}


def enqueue(
    root: Path, path: Path, provenance: dict, owner: dict, *, already_stamped: bool = False
) -> None:
    """Persist a capture receipt before reporting completion to the supervisor."""
    path = path.resolve()
    root = root.resolve()
    if not path.is_relative_to(root):
        raise ValueError("Upload artifact must remain inside its managed release.")
    from bagel_mcp.sink.publish import capture_metadata

    if already_stamped:
        if (
            not all(owner.get(k) for k in ("tenant_id", "robot_id", "installation_id"))
            or capture_metadata.recorded_owner(path) != owner
        ):
            raise ValueError("Managed capture ownership is missing or changed; upload quarantined.")
    else:
        capture_metadata.stamp(path, owner)
    manifest = manifest_for(path, path.name, provenance)
    key = hashlib.sha256(canonical(manifest).encode()).hexdigest()
    _atomic_write(
        root / "uploads" / (key + ".json"),
        canonical(
            {
                "path": str(path.relative_to(root)),
                "manifest": manifest,
                "owner": owner,
            }
        ).encode(),
        mode=0o600,
    )


def _pending_receipts(root: Path) -> list[Path]:
    candidates = []
    for receipt in root.glob("*/uploads/*.json"):
        try:
            candidates.append((receipt.stat().st_mtime, receipt))
        except FileNotFoundError:
            continue
    return [path for _, path in sorted(candidates)]


def _rotate_receipt(receipt: Path) -> None:
    try:
        os.utime(receipt, None)  # Unlike touch, never recreate a renamed receipt.
    except FileNotFoundError:
        pass


def flush_pending(root: Path, directory: Path, limit: int = 8) -> dict:  # noqa: C901 -- one branch per receipt outcome
    """Retry durable capture receipts across worker stops and agent restarts."""
    identity = load_identity(directory)
    uploaded, quarantined, refused = 0, 0, 0
    for receipt in _pending_receipts(root)[:limit]:
        try:
            record = json.loads(receipt.read_text())
            installation = getattr(identity, "installation_id", None)
            if not installation or record["owner"] != {
                "tenant_id": identity.tenant,
                "robot_id": identity.robot_id,
                "installation_id": installation,
            }:
                quarantined += 1
                raise ValueError("Capture belongs to another enrollment; retained locally.")
            release = receipt.parent.parent.resolve()
            observe = _request_observer(release)
            path = (release / record["path"]).resolve()
            if not path.is_relative_to(release):
                raise ValueError("Upload artifact escaped its managed release.")
            from bagel_mcp.sink.publish.capture_metadata import fingerprint

            try:
                source = path.open("rb")
            except FileNotFoundError:
                # The immutable remote object may exist after a lost PUT/confirm
                # response. Confirm verifies its checksum, size and ownership.
                client = UploadClient(directory, record["owner"], observe)
                grant = client.request("presigned", record["manifest"])
                if grant.get("confirmed") is not True:
                    client.request("confirm", {"upload_id": grant["upload_id"]})
                    grant = client.request("presigned", record["manifest"])
                if grant.get("confirmed") is not True:
                    raise RuntimeError("Remote capture is not explicitly confirmed.") from None
                receipt.rename(receipt.with_suffix(".confirmed"))
                uploaded += 1
                continue
            with source:
                if fingerprint(path, source) != record["manifest"]["sha256"]:
                    quarantined += 1
                    raise ValueError("Capture bytes changed; retained locally.")
                UploadClient(directory, record["owner"], observe).upload(
                    path, record["manifest"], source=source
                )
            # Retain the receipt for local audit, but never resend confirmed work.
            receipt.rename(receipt.with_suffix(".confirmed"))
            uploaded += 1
        except RequestTooLargeError:
            # Deterministic: the same receipt would be refused forever. Keep it for
            # local audit as `.oversize`, never retry it, and count it (counters).
            refused += 1
            with contextlib.suppress(FileNotFoundError):
                receipt.rename(receipt.with_suffix(".oversize"))
            log.warning("Capture upload refused locally (%s); receipt retained", REQUEST_OVERSIZE)
        except Exception as exc:
            # Rotate failed receipts behind work not yet attempted. A poisoned
            # capture or a previous enrollment must not starve later files.
            _rotate_receipt(receipt)
            log.warning("Capture upload pending (%s); receipt retained", type(exc).__name__)

    if quarantined:
        log.warning(
            "Capture upload scan: %d quarantined locally; no ownership inferred", quarantined
        )
    return {"uploaded": uploaded, "quarantined": quarantined, "refused": refused}


def _request_observer(release: Path) -> Callable[[int, bool], None]:
    """Count request sizes and refusals in the release's provenance counters."""
    from bagel_mcp.provenance.counters import Counters

    counters = Counters(release)
    return lambda nbytes, refused: counters.request(nbytes, refused=refused)
