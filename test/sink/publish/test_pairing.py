"""Pairing preserves keys across retries and never guesses physical robot identity."""

import base64
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from bagel_mcp.sink.publish import identity, pairing
from test.sink.publish.test_identity import _build_ca_and_robot_cert

CODE = "pair_" + "a" * 32 + "." + "b" * 64


def test_preparation_preserves_key_proof_discovery_and_permissions(tmp_path: Path) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    again = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    assert again == pending
    request = pending["request"]
    csr = x509.load_pem_x509_csr(request["csr_pem"].encode())
    csr.public_key().verify(
        base64.b64decode(request["proof"]),
        pairing.proof_message(request),
        ec.ECDSA(hashes.SHA256()),
    )
    assert csr.is_signature_valid
    assert stat.S_IMODE((tmp_path / "pairing-pending.json").stat().st_mode) == 0o600
    assert pairing.discover(tmp_path)["controller_id"] == request["discovery"]["controller_id"]
    if request["discovery"]["container"]:
        assert request["discovery"]["hardware_serial"] is None
    assert "serial_number" not in request["discovery"]
    with pytest.raises(ValueError, match="changed"):
        pairing.prepare(tmp_path, "https://another.example", CODE)


def response(pending: dict) -> dict:
    csr = x509.load_pem_x509_csr(pending["request"]["csr_pem"].encode())
    cert, ca = _build_ca_and_robot_cert("tenant/robot", csr.public_key())
    return {
        "cert_pem": cert.decode(),
        "ca_pem": ca.decode(),
        "tenant": "tenant",
        "robot_id": "robot",
        "broker_url": "mqtts://fleet.example:8883",
        "expires_at": "2099-01-01",
        "renew_url": "https://fleet.example:9443",
    }


def test_certificate_matches_persisted_key_and_installs_once(tmp_path: Path) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    issued = response(pending)
    pairing.install(tmp_path, pending, issued)
    enrolled = identity.load_identity(tmp_path)
    assert enrolled.tenant == "tenant"
    assert enrolled.key_path.read_text() == pending["private_key_pem"]
    assert not (tmp_path / "pairing-pending.json").exists()
    with pytest.raises(ValueError, match="already enrolled"):
        pairing.install(tmp_path, pending, issued)


def test_wrong_certificate_does_not_commit_identity(tmp_path: Path) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    other = tmp_path / "other"
    other.mkdir()
    different = pairing.prepare(other, "https://fleet.example", CODE)
    with pytest.raises(ValueError, match="does not match"):
        pairing.install(tmp_path, pending, response(different))
    assert not identity.is_enrolled(tmp_path)
    assert json.loads((tmp_path / "pairing-pending.json").read_text()) == pending


def test_install_preserves_valid_installation_id(tmp_path: Path) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    issued = response(pending) | {"installation_id": "inst-9"}
    pairing.install(tmp_path, pending, issued)
    assert identity.load_identity(tmp_path).installation_id == "inst-9"


def test_install_without_installation_id_loads_none(tmp_path: Path) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    pairing.install(tmp_path, pending, response(pending))
    assert identity.load_identity(tmp_path).installation_id is None


def test_install_rejects_invalid_installation_id(tmp_path: Path) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    issued = response(pending) | {"installation_id": "../etc"}
    with pytest.raises(ValueError, match="installation ID"):
        pairing.install(tmp_path, pending, issued)
    assert not identity.is_enrolled(tmp_path)


def test_install_refuses_when_token_enrolment_commits_first(tmp_path: Path) -> None:
    """PR #326 review: the pairing CLI lock does not cover first-boot token
    enrolment, so install must re-check under the shared enrolment lock."""
    import threading

    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    issued = response(pending)
    other = tmp_path / "other"
    other.mkdir()
    winner_pending = pairing.prepare(other, "https://fleet.example", CODE)
    pairing.install(other, winner_pending, response(winner_pending))
    outcome: dict[str, BaseException] = {}

    def _racer() -> None:
        try:
            pairing.install(tmp_path, pending, issued)
        except ValueError as exc:
            outcome["error"] = exc

    entered = threading.Event()
    real_lock = identity.enrollment_lock

    def _signalling_lock(target: object) -> object:
        entered.set()  # install has validated and is about to take the lock
        return real_lock(target)

    with real_lock(tmp_path), pytest.MonkeyPatch.context() as mp:
        mp.setattr(identity, "enrollment_lock", _signalling_lock)
        racer = threading.Thread(target=_racer)
        racer.start()
        assert entered.wait(10)
        racer.join(timeout=0.3)
        assert racer.is_alive()  # blocked behind our lock
        for name in ("robot.key", "robot.crt", "ca.crt", "identity.yaml"):
            (tmp_path / name).write_bytes((other / name).read_bytes())
    racer.join(timeout=10)
    assert "already enrolled" in str(outcome["error"])
    assert (tmp_path / "robot.key").read_bytes() == (other / "robot.key").read_bytes()
    assert (tmp_path / "robot.crt").read_bytes() == (other / "robot.crt").read_bytes()


def test_install_busy_lock_is_a_clear_error_and_keeps_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    issued = response(pending)
    monkeypatch.setattr(identity, "_ENROLL_LOCK_TIMEOUT_S", 0.05)
    outcome: dict[str, BaseException] = {}

    def _installer() -> None:
        try:
            pairing.install(tmp_path, pending, issued)
        except ValueError as exc:
            outcome["error"] = exc

    with identity.enrollment_lock(tmp_path):
        installer = threading.Thread(target=_installer)
        installer.start()
        installer.join(timeout=10)
    assert "busy" in str(outcome["error"])
    assert not identity.is_enrolled(tmp_path)
    assert (tmp_path / "pairing-pending.json").exists()


def test_module_cli_help_does_not_create_identity(tmp_path: Path) -> None:
    identity_dir = tmp_path / "identity"
    result = subprocess.run(  # noqa: S603 -- fixed interpreter/module/arguments
        [sys.executable, "-m", "bagel_mcp.sink.publish.pairing", "--help"],
        env={**os.environ, "FLEET_IDENTITY_DIRECTORY": str(identity_dir)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert "--resume" in result.stdout
    assert "--code" in result.stdout
    assert not identity_dir.exists()
