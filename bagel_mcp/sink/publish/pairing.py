"""Pair a controller with an operator-approved fleet asset; no inbound networking."""

# CLI output deliberately contains only public identity facts.
# ruff: noqa: T201
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import pathlib
import platform
import re
import socket
import time
import urllib.error
import urllib.request
import uuid

from filelock import FileLock, Timeout

from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import identity, require_fleet


def _durable_write(target: pathlib.Path, data: bytes, *, mode: int | None = None) -> None:
    identity._atomic_write(target, data, mode=mode)
    with target.open("rb") as handle:
        os.fsync(handle.fileno())
    directory_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def discover(directory: pathlib.Path) -> dict:
    """Report local facts; a container never claims its VM metadata is robot hardware."""
    from bagel_mcp.sink.publish.heartbeat import bagel_version

    controller_file = directory / "controller-id"
    if not controller_file.exists():
        _durable_write(controller_file, ("ctl_" + uuid.uuid4().hex).encode(), mode=0o600)
    controller_id = controller_file.read_text().strip()
    if not re.fullmatch(r"ctl_[a-f0-9]{32}", controller_id):
        raise ValueError("Invalid persisted controller ID")
    container = pathlib.Path("/.dockerenv").exists() or pathlib.Path("/run/.containerenv").exists()

    def hardware(name: str) -> str | None:
        if container or platform.system() != "Linux":
            return None
        try:
            value = (pathlib.Path("/sys/class/dmi/id") / name).read_text().strip()
            if not value or value.lower() in {
                "none",
                "unknown",
                "default string",
                "to be filled by o.e.m.",
            }:
                return None
            return value[:200]
        except OSError:
            return None

    return {
        "controller_id": controller_id,
        "hostname": socket.gethostname()[:200],
        "platform": platform.system()[:200],
        "architecture": platform.machine()[:100],
        "bagel_version": bagel_version()[:100],
        "build_id": os.environ.get("BAGEL_BUILD_ID", "")[:200],
        "vcs_ref": os.environ.get("BAGEL_VCS_REF", "")[:100],
        "container": container,
        "hardware_manufacturer": hardware("sys_vendor"),
        "hardware_serial": hardware("product_serial"),
    }


def proof_message(request: dict) -> bytes:
    """Canonical, domain-separated controller proof shared with the fleet protocol."""
    value = {key: request[key] for key in ("pairing_id", "csr_pem", "discovery")}
    return (
        b"bagel.pairing.v1\n"
        + json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    )


def prepare(directory: pathlib.Path, url: str, code: str) -> dict:
    """Persist key, CSR and request together BEFORE the first outbound attempt."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    identity._validate_enroll_url(url)
    if not re.fullmatch(r"pair_[a-f0-9]{32}\.[a-f0-9]{64}", code):
        raise ValueError("Invalid pairing code")
    pending_path = directory / "pairing-pending.json"
    pairing_id, token = code.split(".")
    if pending_path.exists():
        pending = json.loads(pending_path.read_text())
        if pending["request"]["pairing_id"] == pairing_id:
            if pending["url"] != url or pending["request"]["token"] != token:
                raise ValueError("Pairing endpoint or code changed")
            return pending
        # An explicit new code starts a new attempt; old key retained for recovery.
        backup = directory / ("pairing-previous-" + pending["request"]["pairing_id"] + ".json")
        pending_path.replace(backup)
    key_pem, csr_pem = identity.generate_key_and_csr()
    private_key = serialization.load_pem_private_key(key_pem, password=None)
    request = {
        "pairing_id": pairing_id,
        "token": token,
        "csr_pem": csr_pem.decode(),
        "discovery": discover(directory),
    }
    request["proof"] = base64.b64encode(
        private_key.sign(proof_message(request), ec.ECDSA(hashes.SHA256()))
    ).decode()
    fingerprint = hashlib.sha256(
        private_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    ).hexdigest()
    pending = {
        "url": url,
        "request": request,
        "private_key_pem": key_pem.decode(),
        "public_key_sha256": fingerprint,
    }
    _durable_write(pending_path, json.dumps(pending).encode(), mode=0o600)
    return pending


def exchange(pending: dict) -> dict:
    """Never expose request data or server error bodies in terminal/log output."""
    identity._validate_enroll_url(pending["url"])
    request = urllib.request.Request(  # noqa: S310 -- URL validated above
        pending["url"].rstrip("/") + "/v1/pairing",
        data=json.dumps(pending["request"]).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            return json.loads(response.read(65537))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 409, 410, 422):
            raise ValueError(
                "Pairing denied or expired. Check the asset page before starting a new attempt."
            ) from None
        raise ConnectionError("Pairing service unavailable; retrying the same request") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        raise ConnectionError("Pairing service unavailable; retrying the same request") from None


def _validate_issued_connection(response: dict) -> None:
    """Check the issued broker URL, CA certificate and expiry before anything is written."""
    from cryptography import x509

    if not response["broker_url"].startswith("mqtts://"):
        raise ValueError("Pairing requires a TLS fleet broker")
    x509.load_pem_x509_certificate(response["ca_pem"].encode())
    if not identity.valid_expires_at(response["expires_at"]):
        # A naive or unparsable expiry would make every renewal check fail,
        # so the certificate would silently expire.
        raise ValueError("Issued identity has an invalid expiry time")


def _optional_identity_fields(response: dict) -> dict:
    """Validate the optional installation_id and credential_generation; return those present."""
    checks = {
        "installation_id": (identity.valid_installation_id, "installation ID"),
        "credential_generation": (identity.valid_credential_generation, "credential generation"),
    }
    present = {}
    for key, (valid, label) in checks.items():
        value = response.get(key)
        if value is not None:
            if not valid(value):
                raise ValueError(f"Issued identity has an invalid {label}")
            present[key] = value
    return present


def install(directory: pathlib.Path, pending: dict, response: dict) -> None:
    """Validate the issued identity and commit the identity document last."""
    import yaml
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.x509.oid import NameOID

    cert = x509.load_pem_x509_certificate(response["cert_pem"].encode())
    fingerprint = hashlib.sha256(
        cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    ).hexdigest()
    if fingerprint != pending["public_key_sha256"]:
        raise ValueError("Issued certificate does not match this controller's key")
    expected_cn = response["tenant"] + "/" + response["robot_id"]
    if cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value != expected_cn:
        raise ValueError("Issued certificate identity mismatch")
    _validate_issued_connection(response)
    if response.get("renew_url"):
        identity._validate_enroll_url(response["renew_url"])
    optional = _optional_identity_fields(response)
    document = {key: response[key] for key in ("tenant", "robot_id", "broker_url", "expires_at")}
    document.update(
        enroll_url=pending["url"], key_file="robot.key", cert_file="robot.crt", ca_file="ca.crt"
    )
    if response.get("renew_url"):
        document["renew_url"] = response["renew_url"]
    document.update(optional)  # absent fields: the document is exactly the legacy one
    # Same commit lock as first-boot token enrolment (identity.enroll): the
    # CLI's own .pairing.lock does not cover that path, so without this both
    # could pass the enrolled check and interleave writes to the same files.
    try:
        with identity.enrollment_lock(directory):
            if identity.is_enrolled(directory):
                raise ValueError("Controller is already enrolled; refusing to replace its identity")
            _durable_write(directory / "robot.key", pending["private_key_pem"].encode(), mode=0o600)
            _durable_write(directory / "robot.crt", response["cert_pem"].encode())
            _durable_write(directory / "ca.crt", response["ca_pem"].encode())
            _durable_write(directory / "identity.yaml", yaml.safe_dump(document).encode())
    except identity.LockTimeout as exc:
        # Nothing written; the pending key is kept, so --resume retries safely.
        raise ValueError(identity.ENROLL_BUSY_REASON) from exc
    (directory / "pairing-pending.json").unlink(missing_ok=True)


async def activate() -> bool:
    """Ask the running local server to reload its identity and existing stream rules."""
    from mcp import ClientSession
    from mcp.client.sse import sse_client

    try:
        async with sse_client(f"http://127.0.0.1:{settings.MCP_SERVER_PORT}/sse") as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("stream_live_topics", {})
                return not result.isError
    except Exception:
        return False


PAIRING_ID_INVALID = "Invalid --pairing-id: expected pair_ followed by 32 lowercase hex characters."
PAIRING_ID_NO_PENDING = (
    "No saved pairing attempt for pairing ID {pairing_id}. Nothing was installed. "
    "Start pairing again from this asset's page."
)
PAIRING_ID_MISMATCH = (
    "The saved pairing attempt is not for pairing ID {pairing_id}. Nothing was installed. "
    "Start pairing again from this asset's page."
)


class PairingIdMismatchError(ValueError):
    """``--resume --pairing-id`` named a different attempt than pairing-pending.json holds."""


def load_pending(directory: pathlib.Path, pairing_id: str | None = None) -> dict:
    """Load pairing-pending.json for ``--resume``, optionally pinned to ``pairing_id``.

    Another asset's attempt can replace pairing-pending.json in the same
    identity directory; resuming it blindly would install that asset's
    certificate. With ``pairing_id`` this refuses unless the saved attempt
    is for exactly that pairing, before any network call or write.

    Raises:
        PairingIdMismatchError: ``pairing_id`` is malformed, no attempt is
            saved, or the saved attempt is for another pairing ID. The
            message is operator-facing and safe to print.

    """
    pending_path = directory / "pairing-pending.json"
    if pairing_id is not None and not re.fullmatch(r"pair_[a-f0-9]{32}", pairing_id):
        raise PairingIdMismatchError(PAIRING_ID_INVALID)
    if pairing_id is not None and not pending_path.exists():
        raise PairingIdMismatchError(PAIRING_ID_NO_PENDING.format(pairing_id=pairing_id))
    pending = json.loads(pending_path.read_text())
    if pairing_id is not None and pending.get("request", {}).get("pairing_id") != pairing_id:
        raise PairingIdMismatchError(PAIRING_ID_MISMATCH.format(pairing_id=pairing_id))
    return pending


ACTIVE_FILE = ".pairing-active.json"
MAX_PORT = 65535
# Exit status when ``--resume`` finds the same attempt already running in the
# Bagel server (browser setup): nothing is wrong and nothing was changed, but
# nothing is installed yet either. Automation must not read 0 as "paired".
EXIT_IN_PROGRESS = 0


def mark_active(directory: pathlib.Path, pending: dict, port: int | None = None) -> None:
    """Record which attempt the holder of ``.pairing.lock`` is running.

    Public fields only. Written after taking the lock and removed before
    releasing it; a CLI that takes the lock removes any stale copy, so it is
    only trusted while the lock is held by someone else. ``port`` is the
    port the holder's setup page is served on, for the CLI's follow-up link.
    """
    marker: dict = {
        "pairing_id": pending["request"]["pairing_id"],
        "public_key_sha256": pending["public_key_sha256"],
    }
    if port is not None:
        marker["port"] = port
    identity._atomic_write(directory / ACTIVE_FILE, json.dumps(marker).encode(), mode=0o600)


def clear_active(directory: pathlib.Path) -> None:
    """Remove the active-attempt marker (called while holding the lock)."""
    (directory / ACTIVE_FILE).unlink(missing_ok=True)


def active_attempt(directory: pathlib.Path) -> dict | None:
    """Return the lock holder's public attempt fields, or None if unknown."""
    try:
        marker = json.loads((directory / ACTIVE_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(marker, dict) or not all(
        isinstance(marker.get(key), str) for key in ("pairing_id", "public_key_sha256")
    ):
        return None
    port = marker.get("port")
    if not (type(port) is int and 0 < port <= MAX_PORT):
        marker.pop("port", None)
    return marker


def _lock_busy(directory: pathlib.Path, args: argparse.Namespace) -> int:
    """Explain a held ``.pairing.lock`` without touching any pairing state.

    A resume whose saved attempt is the one the lock holder reports running
    (same pairing ID and public key) is already in progress: say so and how
    to finish it. A wrong ``--pairing-id`` is refused as usual. Anything else
    is a plain busy message.
    """
    if args.resume:
        try:
            pending = load_pending(directory, args.pairing_id)
        except PairingIdMismatchError as exc:
            print(str(exc))
            return 1
        except (OSError, ValueError, AttributeError, TypeError):
            pending = None  # unreadable or wrong-shape saved attempt
        active = active_attempt(directory)
        try:
            pairing_id = pending["request"]["pairing_id"]
            fingerprint = pending["public_key_sha256"]
        except (KeyError, TypeError):
            pairing_id = fingerprint = None
        if (
            active
            and pairing_id
            and active["pairing_id"] == pairing_id
            and active["public_key_sha256"] == fingerprint
        ):
            print(f"Pairing {pairing_id} is already in progress in the Bagel server.")
            print("Public key SHA-256: " + fingerprint)
            page = f"/fleet/connect#pairing_id={pairing_id}"
            if "port" in active:
                page = f"http://localhost:{active['port']}{page}"
            print(
                "Compare this fingerprint on the asset page and confirm there; the server "
                f"installs the certificate. Follow it on the Bagel setup page: {page}"
            )
            return EXIT_IN_PROGRESS
    print(
        "Another pairing is in progress on this controller (the pairing lock is held). "
        "Let it finish or stop it, then retry."
    )
    return 1


def resume_command(pairing_id: str | None) -> str:
    """Return the resume flags to advise: pinned to ``pairing_id`` when it is known.

    A bare ``--resume`` resumes whatever pairing-pending.json holds, which
    another asset's attempt may have replaced; naming the pairing ID makes
    the resume refuse that (see ``load_pending``).
    """
    if pairing_id and re.fullmatch(r"pair_[a-f0-9]{32}", pairing_id):
        return "--resume --pairing-id " + pairing_id
    return "--resume"


def _parse_args() -> argparse.Namespace:
    """Parse and validate the CLI arguments (usage errors exit via argparse)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url")
    parser.add_argument("--code")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--pairing-id",
        help="with --resume: only resume the saved attempt for this pairing ID",
    )
    args = parser.parse_args()
    resume = args.resume and not args.code and not args.url
    fresh = bool(args.url and args.code and not args.resume)
    if not (resume or fresh):
        parser.error("use --url and --code, or --resume")
    if args.pairing_id is not None and not args.resume:
        parser.error("--pairing-id is only valid with --resume")
    return args


def main() -> int:  # noqa: C901, PLR0911, PLR0912, PLR0915 -- explicit CLI lifecycle and recovery branches
    """Run from the same environment and identity volume as the Bagel server."""
    args = _parse_args()
    # Set only once an attempt is actually saved (loaded or prepared), so
    # recovery advice never names an attempt that does not exist.
    pairing_id: str | None = None
    require_fleet()
    directory = pathlib.Path(settings.FLEET_IDENTITY_DIRECTORY)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    try:
        held = FileLock(str(directory / ".pairing.lock"), timeout=0).acquire()
    except Timeout:
        return _lock_busy(directory, args)
    except OSError:
        print(
            "Pairing could not start: the pairing lock in "
            f"{directory} is not writable. Check the identity volume's permissions."
        )
        return 1
    try:
        with held:  # releases the lock on exit
            clear_active(directory)  # left by a holder that died with the lock
            if identity.is_enrolled(directory):
                print(
                    "This controller is already enrolled. "
                    "Use the fleet controller replacement workflow to change it."
                )
                return 1
            if args.resume:
                try:
                    pending = load_pending(directory, args.pairing_id)
                except PairingIdMismatchError as exc:
                    print(str(exc))
                    return 1
            else:
                pending = prepare(directory, args.url, args.code)
            pairing_id = pending["request"]["pairing_id"]
            print("Controller ID: " + pending["request"]["discovery"]["controller_id"], flush=True)
            print("Public key SHA-256: " + pending["public_key_sha256"], flush=True)
            print(
                "Waiting for operator confirmation on the asset page. "
                "Compare this fingerprint before confirming.",
                flush=True,
            )
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                try:
                    response = exchange(pending)
                except ConnectionError:
                    time.sleep(3)
                    continue
                if response.get("status") == "issued":
                    install(directory, pending, response)
                    print("Controller paired; certificate installed.", flush=True)
                    if asyncio.run(activate()):
                        print("Existing fleet streaming configuration reloaded.")
                    else:
                        print("Restart the Bagel server to load the new identity.")
                    return 0
                if response.get("status") != "awaiting_confirmation":
                    raise ValueError("Unexpected pairing status")
                time.sleep(3)
            print(
                f"Still pending. Run this module with {resume_command(pairing_id)} "
                "to retry using the same key."
            )
            return 1
    except KeyboardInterrupt:
        print(
            f"Pairing interrupted. Use {resume_command(pairing_id)} to continue with the saved key."
        )
        return 1
    except Exception:
        # Do not echo argparse input, key material, tokens, or remote response bodies.
        print(
            "Pairing could not finish. Check the asset page; "
            f"use {resume_command(pairing_id)} after a network interruption."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
