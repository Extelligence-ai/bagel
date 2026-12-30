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
        "expires_at": "2099-01-01T00:00:00Z",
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


@pytest.mark.parametrize("expires_at", ["2099-01-01", "2099-01-01T00:00:00", None, "soon"])
def test_install_rejects_an_expiry_renewal_could_never_parse(
    tmp_path: Path, expires_at: object
) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    issued = response(pending) | {"expires_at": expires_at}
    with pytest.raises(ValueError, match="expiry"):
        pairing.install(tmp_path, pending, issued)
    assert not identity.is_enrolled(tmp_path)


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


def test_install_without_generation_writes_the_byte_identical_legacy_document(
    tmp_path: Path,
) -> None:
    import yaml

    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    pairing.install(tmp_path, pending, response(pending))
    expected = yaml.safe_dump(
        {
            "tenant": "tenant",
            "robot_id": "robot",
            "broker_url": "mqtts://fleet.example:8883",
            "expires_at": "2099-01-01T00:00:00Z",
            "enroll_url": "https://fleet.example",
            "key_file": "robot.key",
            "cert_file": "robot.crt",
            "ca_file": "ca.crt",
            "renew_url": "https://fleet.example:9443",
        }
    ).encode()
    assert (tmp_path / "identity.yaml").read_bytes() == expected
    assert identity.load_identity(tmp_path).credential_generation is None


def test_install_stores_a_valid_credential_generation(tmp_path: Path) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    pairing.install(tmp_path, pending, {**response(pending), "credential_generation": 4})
    assert identity.load_identity(tmp_path).credential_generation == 4


@pytest.mark.parametrize("bad", [0, True, 1.0, "4", 2**31])
def test_install_rejects_an_invalid_credential_generation(tmp_path: Path, bad: object) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    with pytest.raises(ValueError, match="credential generation"):
        pairing.install(tmp_path, pending, {**response(pending), "credential_generation": bad})
    assert not (tmp_path / "identity.yaml").exists()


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


OTHER_CODE = "pair_" + "c" * 32 + "." + "d" * 64


def _run_cli(
    monkeypatch: pytest.MonkeyPatch, directory: Path, argv: list[str], exchanged: list[dict]
) -> int:
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(directory))
    monkeypatch.setattr(pairing, "require_fleet", lambda: None)

    def _exchange(pending: dict) -> dict:
        exchanged.append(pending)
        return response(pending) | {"status": "issued"}

    async def _activate() -> bool:
        return False

    monkeypatch.setattr(pairing, "exchange", _exchange)
    monkeypatch.setattr(pairing, "activate", _activate)
    monkeypatch.setattr(sys, "argv", ["pairing", *argv])
    return pairing.main()


def test_resume_with_matching_pairing_id_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairing.prepare(tmp_path, "https://fleet.example", CODE)
    exchanged: list[dict] = []
    code = _run_cli(
        monkeypatch, tmp_path, ["--resume", "--pairing-id", CODE.split(".")[0]], exchanged
    )
    assert code == 0
    assert len(exchanged) == 1
    assert identity.is_enrolled(tmp_path)


def test_resume_with_another_pairing_id_refuses_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another asset's attempt replaced pairing-pending.json: refuse it."""
    pending = pairing.prepare(tmp_path, "https://fleet.example", OTHER_CODE)
    wanted = CODE.split(".")[0]
    exchanged: list[dict] = []
    code = _run_cli(monkeypatch, tmp_path, ["--resume", "--pairing-id", wanted], exchanged)
    assert code == 1
    assert exchanged == []  # no network call
    assert not identity.is_enrolled(tmp_path)
    assert json.loads((tmp_path / "pairing-pending.json").read_text()) == pending
    assert pairing.PAIRING_ID_MISMATCH.format(pairing_id=wanted) in capsys.readouterr().out


def test_resume_with_pairing_id_and_no_saved_attempt_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wanted = CODE.split(".")[0]
    code = _run_cli(monkeypatch, tmp_path, ["--resume", "--pairing-id", wanted], [])
    assert code == 1
    assert pairing.PAIRING_ID_NO_PENDING.format(pairing_id=wanted) in capsys.readouterr().out
    assert not identity.is_enrolled(tmp_path)


def test_resume_with_malformed_pairing_id_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pairing.prepare(tmp_path, "https://fleet.example", CODE)
    code = _run_cli(monkeypatch, tmp_path, ["--resume", "--pairing-id", "pair_XYZ"], [])
    assert code == 1
    assert pairing.PAIRING_ID_INVALID in capsys.readouterr().out
    assert not identity.is_enrolled(tmp_path)


def test_bare_resume_still_resumes_the_saved_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairing.prepare(tmp_path, "https://fleet.example", OTHER_CODE)
    exchanged: list[dict] = []
    assert _run_cli(monkeypatch, tmp_path, ["--resume"], exchanged) == 0
    assert exchanged[0]["request"]["pairing_id"] == OTHER_CODE.split(".")[0]
    assert identity.is_enrolled(tmp_path)


def test_pairing_id_without_resume_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(SystemExit):
        _run_cli(
            monkeypatch,
            tmp_path,
            ["--url", "https://fleet.example", "--code", CODE, "--pairing-id", "pair_" + "a" * 32],
            [],
        )


@pytest.mark.parametrize(
    ("raised", "expected_prefix"),
    [(KeyboardInterrupt(), "Pairing interrupted."), (ValueError("denied"), "Pairing could not")],
)
def test_recovery_messages_pin_the_pairing_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raised: BaseException,
    expected_prefix: str,
) -> None:
    """Recovery advice names the pairing ID, so following it can never resume
    another asset's attempt that replaced pairing-pending.json."""
    from bagel_mcp.settings import settings

    pairing.prepare(tmp_path, "https://fleet.example", CODE)

    def _exchange(_pending: dict) -> dict:
        raise raised

    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(pairing, "require_fleet", lambda: None)
    monkeypatch.setattr(pairing, "exchange", _exchange)
    monkeypatch.setattr(sys, "argv", ["pairing", "--resume"])  # bare resume
    assert pairing.main() == 1
    out = capsys.readouterr().out
    assert expected_prefix in out
    assert "--resume --pairing-id " + CODE.split(".")[0] in out


def test_fresh_pairing_recovery_message_pins_the_pairing_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _exchange(_pending: dict) -> dict:
        raise ValueError("denied")

    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(pairing, "require_fleet", lambda: None)
    monkeypatch.setattr(pairing, "exchange", _exchange)
    monkeypatch.setattr(
        sys, "argv", ["pairing", "--url", "https://fleet.example", "--code", OTHER_CODE]
    )
    assert pairing.main() == 1
    assert "--resume --pairing-id " + OTHER_CODE.split(".")[0] in capsys.readouterr().out


def test_failed_prepare_does_not_advise_an_unsaved_pairing_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(pairing, "require_fleet", lambda: None)
    monkeypatch.setattr(sys, "argv", ["pairing", "--url", "ftp://fleet.example", "--code", CODE])
    assert pairing.main() == 1  # prepare rejects the URL: nothing saved
    out = capsys.readouterr().out
    assert not (tmp_path / "pairing-pending.json").exists()
    assert "use --resume after" in out
    assert "--pairing-id" not in out


def test_resume_command_without_a_known_id_is_bare() -> None:
    assert pairing.resume_command(None) == "--resume"
    assert pairing.resume_command("not-an-id") == "--resume"
    assert pairing.resume_command("pair_" + "e" * 32) == "--resume --pairing-id pair_" + "e" * 32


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
