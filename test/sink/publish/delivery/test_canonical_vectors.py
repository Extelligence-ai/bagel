"""Canonical JSON / digest: byte-for-byte vectors and the neutral-module re-export.

The vectors were generated from the pre-move code. Every byte here is a wire
contract with the fleet service (capture digests, application release labels,
upload receipts and signed upload proofs), so the expected values are literals.
"""

import base64
import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bagel_mcp.sink.publish import uploads
from bagel_mcp.sink.publish.applications import contract as application_contract
from bagel_mcp.sink.publish.delivery import contract

VECTORS = json.loads(Path(__file__).with_name("contract-v1.json").read_text())
CONTRACT_V1_SHA256 = "40bbdf7d8942e5f86ed6cf63476b0d58fc174e04117c543a7f3fb707c2ba64b0"

IMAGE = "registry.example/app@sha256:" + "a" * 64
PAIR = {"software": {"version": "1", "image": IMAGE, "model_mode": "bundled"}, "model": None}
BINDING = {"tenant_id": "t1", "installation_id": "i1", "credential_generation": 1}
INVENTORY = {
    "runtime": "docker-application-v1",
    "platform": "linux/amd64",
    "ready": True,
    "healthy": True,
    "current": PAIR,
    "capabilities": ["fleet-model-v1"],
}

# (value, canonical, sha256) as produced before the move.
DIGEST_VECTORS = [
    (
        PAIR,
        '{"model":null,"software":{"image":"' + IMAGE + '","model_mode":"bundled","version":"1"}}',
        "3ead334b8a5a22d122aef9c625f944098673f1a87bdb83dfb11f84dfd45b00ae",
    ),
    (
        BINDING,
        '{"credential_generation":1,"installation_id":"i1","tenant_id":"t1"}',
        "7b7905b0a11907a2a48c5f5be08b7a793893cb00e2dcc02b79702f311d9e332b",
    ),
    (
        INVENTORY,
        '{"capabilities":["fleet-model-v1"],"current":{"model":null,"software":{"image":"'
        + IMAGE
        + '","model_mode":"bundled","version":"1"}},"healthy":true,'
        '"platform":"linux/amd64","ready":true,"runtime":"docker-application-v1"}',
        "e1b51e9321db8d3d55ef45ef237e00a39c03e72e180f6552bee741a048197bcc",
    ),
    (
        {"model": "m", "target": "tgt_x"},
        '{"model":"m","target":"tgt_x"}',
        "e8c1997f11cb0e37729d0f183936fe6111addc93c18440488a7b6ca1f794ad22",
    ),
    ("tgt_x", '"tgt_x"', "a118142df467281a78695b40fac1c991569b55ccca4fb468ec524a300c8afb31"),
    (
        {"unicode": "é", "f": 1.5, "n": None, "l": [3, 1]},
        '{"f":1.5,"l":[3,1],"n":null,"unicode":"\\u00e9"}',
        "e591bdbd66f12c83ee6c0ace2451fc79469fde25fed70937320eeafe617e8b9f",
    ),
]


def test_contract_vectors_file_is_unchanged() -> None:
    """contract-v1.json is shared with the fleet service and must stay byte-identical."""
    data = Path(__file__).with_name("contract-v1.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == CONTRACT_V1_SHA256


@pytest.mark.parametrize("vector", VECTORS)
def test_contract_v1_vectors_through_every_import_path(vector: dict) -> None:
    from bagel_mcp.provenance import canonical as neutral

    spec = contract.validate(vector["spec"])
    for module in (neutral, contract, application_contract):
        assert module.canonical(spec) == vector["canonical"]
        assert module.digest(spec) == vector["sha256"]
    assert uploads.canonical(spec) == vector["canonical"]


@pytest.mark.parametrize(("value", "encoded", "sha"), DIGEST_VECTORS)
def test_application_digest_vectors(value: object, encoded: str, sha: str) -> None:
    """desired_digest, expected_inventory and bagel.owner / bagel.release labels."""
    for module in (contract, application_contract):
        assert module.canonical(value) == encoded
        assert module.digest(value) == sha
    assert uploads.canonical(value) == encoded


def test_application_release_validation_round_trips_canonically() -> None:
    release = {
        "schema": "fleet.application.v1",
        "name": "Inspector",
        "version": "1.0",
        "kind": "software",
        "application": "inspector",
        "runtime": "docker-application-v1",
        "platforms": ["linux/amd64"],
        "software": {"version": "1", "image": IMAGE, "model_mode": "bundled"},
    }
    validated = application_contract.validate(release)
    assert application_contract.canonical(validated) == application_contract.canonical(release)
    assert application_contract.digest(validated) == (
        "7aeac66ffe83900c20d30d0724a486fdd27e9ac659ff471ebbcdda2677781193"
    )
    assert application_contract.validate_state(PAIR) is PAIR
    assert (
        application_contract.digest(application_contract.validate_state(PAIR))
        == (DIGEST_VECTORS[0][2])
    )


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, {"v": [1, math.nan]}])
def test_nonfinite_values_are_rejected_everywhere(bad: object) -> None:
    for encode in (
        contract.canonical,
        contract.digest,
        application_contract.canonical,
        application_contract.digest,
        uploads.canonical,
    ):
        with pytest.raises(ValueError):
            encode(bad)


@pytest.fixture
def fleet_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "ARTIFACT_DIRECTORY", str(tmp_path / "artifacts"))
    monkeypatch.setattr(settings, "FLEET_DELIVERY_DIRECTORY", str(tmp_path / "delivery"))


RECEIPT_KEY = "e455daf11d46f669a13def778f3c080f12ff1b235547389c6828e0e00d7c0b94"
RECEIPT_BYTES = (
    b'{"manifest":{"filename":"clip.mcap","origin":"real","run_id":"run-1",'
    b'"sha256":"67905ad3cc2dd52b1f5f6a6d2814de0396618b29b4238b9af5207aeb69936e6d",'
    b'"size_bytes":4},"owner":{"installation_id":"i1","robot_id":"robot","tenant_id":"org"},'
    b'"path":"artifacts/clip.mcap"}'
)


@pytest.mark.usefixtures("fleet_dirs")
def test_upload_receipt_key_and_bytes(tmp_path: Path) -> None:
    root = tmp_path / "release"
    path = root / "artifacts" / "clip.mcap"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"clip")
    owner = {"tenant_id": "org", "robot_id": "robot", "installation_id": "i1"}
    uploads.enqueue(root, path, {"run_id": "run-1", "origin": "real"}, owner)
    (receipt,) = (root / "uploads").glob("*.json")
    assert receipt.name == RECEIPT_KEY + ".json"
    assert receipt.read_bytes() == RECEIPT_BYTES


PROOF_PAYLOAD = {"filename": "clip.mcap", "sha256": "0" * 64, "size_bytes": 4, "run_id": "run-1"}
PROOF_BYTES = (
    b"fleet-upload-v1\nPOST\n/fleet/uploads/presigned\n1700000000\n"
    b'{"filename":"clip.mcap","run_id":"run-1","sha256":"' + b"0" * 64 + b'","size_bytes":4}'
)


def test_signed_upload_proof_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The signed proof message is exactly PROOF_BYTES (ECDSA verifies only on equality)."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock

    import httpx
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    import bagel_mcp.sink.publish

    monkeypatch.setattr(bagel_mcp.sink.publish, "require_fleet", lambda: None)
    key = ec.generate_private_key(ec.SECP256R1())
    key_path = tmp_path / "robot.key"
    cert_path = tmp_path / "robot.crt"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "org/robot")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    identity = SimpleNamespace(
        tenant="org",
        robot_id="robot",
        enroll_url="https://fleet.example/enroll",
        cert_path=cert_path,
        key_path=key_path,
    )
    monkeypatch.setattr(uploads, "load_identity", lambda _: identity)
    monkeypatch.setattr(uploads.time, "time", lambda: 1700000000.5)
    post = Mock(return_value=httpx.Response(200, json={"upload_id": "one"}))
    monkeypatch.setattr(httpx.Client, "post", post)
    uploads.UploadClient(tmp_path, {"tenant_id": "org", "robot_id": "robot"}).request(
        "presigned", PROOF_PAYLOAD
    )
    envelope = post.call_args.kwargs["json"]
    assert envelope["timestamp"] == 1700000000
    cert.public_key().verify(
        base64.b64decode(envelope["signature"]), PROOF_BYTES, ec.ECDSA(hashes.SHA256())
    )


def test_every_import_path_is_the_same_function_object() -> None:
    from bagel_mcp.provenance import canonical as neutral

    assert contract.canonical is neutral.canonical
    assert contract.digest is neutral.digest
    assert application_contract.canonical is neutral.canonical
    assert application_contract.digest is neutral.digest
    assert uploads.canonical is neutral.canonical


def test_neutral_module_imports_only_the_standard_library() -> None:
    """The delivery worker imports the contract before any heavy dependency."""
    code = (
        "import sys; before = set(sys.modules); "
        "import bagel_mcp.provenance.canonical; "
        "new = {m.split('.')[0] for m in set(sys.modules) - before}; "
        "print(sorted(m for m in new if m != 'bagel_mcp' and m not in sys.stdlib_module_names))"
    )
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and code
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
