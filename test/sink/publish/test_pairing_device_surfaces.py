"""Device-pairing surfaces: the MCP fleet_status block and the setup page's ``device`` object."""

import json
import sys
import time
from pathlib import Path

import pytest

from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import control, pairing_ui
from bagel_mcp.sink.publish import pairing_device as pd

URL = "https://fleet.example"
DEVICE_CODE = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"


@pytest.fixture
def directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "identity"
    path.mkdir(mode=0o700)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(path))
    monkeypatch.setattr(settings, "FLEET_ENROLL_URL", URL)
    return path


def pending_state(directory: Path, now: float) -> dict:
    keyed = pd.new_attempt(directory, URL)
    body = {
        "pairing_id": "dpair_" + "2" * 32,
        "device_code": DEVICE_CODE,
        "user_code": "BCDF-GH23",
        "public_key_sha256": keyed["public_key_sha256"],
        "verification_uri": "https://fleet.example/robots",
        "expires_in": 600,
        "interval": 5,
    }
    clock = pd.Clock(wall=now, mono=10.0, boot_id=None, process="p")
    state = pd.parse_start_response(keyed, body, clock)
    pd.save_state(directory, state)  # the secret state sits right beside the status file
    return state


def assert_no_secret(value: object) -> None:
    text = json.dumps(value)
    assert DEVICE_CODE not in text
    assert "PRIVATE KEY" not in text
    assert "CERTIFICATE REQUEST" not in text
    assert "dpair_" not in text  # the pairing_id is not part of the show schema


# -- MCP fleet_status -------------------------------------------------------------------


def test_flag_off_reads_and_imports_nothing(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", False)
    # Any import of the device-pairing module would now fail.
    monkeypatch.setitem(sys.modules, "bagel_mcp.sink.publish.pairing_device", None)
    assert control.fleet_status()["device_pairing"] is None


def test_flag_on_reports_exactly_the_show_object(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    now = time.time()
    state = pending_state(directory, now)
    pd.write_status(directory, state, now)
    block = control.fleet_status()["device_pairing"]
    assert block == pd.show(directory, time.time())[0]
    assert list(block) == list(pd.SHOW_KEYS)
    assert block["user_code"] == "BCDF-GH23"
    assert_no_secret(control.fleet_status())


@pytest.mark.parametrize("display", ["backoff", "installing", "denied", "conflict"])
def test_no_code_whenever_show_hides_it(
    directory: Path, monkeypatch: pytest.MonkeyPatch, display: str
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    now = time.time()
    pd.write_status(directory, pending_state(directory, now), now, display_state=display)
    block = control.fleet_status()["device_pairing"]
    assert (block["state"], block["user_code"], block["verification_uri"]) == (display, None, None)


def test_expired_code_is_hidden(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    started = time.time() - 700  # the 600 s code expired 100 s ago
    state = pending_state(directory, started)
    pd.write_status(directory, state, time.time())  # fresh status, expired code
    block = control.fleet_status()["device_pairing"]
    assert block["state"] == "pending"
    assert block["user_code"] is None


def test_no_status_file_is_the_none_shape(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    block = control.fleet_status()["device_pairing"]
    assert block["state"] == "none"
    assert block["user_code"] is None


def test_tampered_status_never_leaks_an_injected_secret(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    now = time.time()
    pd.write_status(directory, pending_state(directory, now), now)
    status = json.loads((directory / pd.STATUS_FILE).read_text())
    status["device_code"] = DEVICE_CODE
    (directory / pd.STATUS_FILE).write_text(json.dumps(status))
    block = control.fleet_status()["device_pairing"]
    assert block["state"] == "none"
    assert_no_secret(block)


# -- setup page -----------------------------------------------------------------------------


def test_setup_page_status_has_no_device_object_with_the_flag_off(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", False)
    monkeypatch.setitem(sys.modules, "bagel_mcp.sink.publish.pairing_device", None)
    assert "device" not in pairing_ui.BrowserPairing(directory, URL).status()


def test_setup_page_status_carries_the_show_object(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    now = time.time()
    pd.write_status(directory, pending_state(directory, now), now)
    status = pairing_ui.BrowserPairing(directory, URL).status()
    assert status["device"] == pd.show(directory, time.time())[0]
    assert status["device"]["user_code"] == "BCDF-GH23"
    assert_no_secret(status)


def test_setup_page_hides_the_code_while_another_method_pairs(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    now = time.time()
    pd.write_status(directory, pending_state(directory, now), now, display_state="backoff")
    device = pairing_ui.BrowserPairing(directory, URL).status()["device"]
    assert (device["state"], device["user_code"]) == ("backoff", None)


def test_stale_unexpired_pending_status_is_flagged_and_the_page_hides_it(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    started = time.time() - 300  # the code is still valid for 300 s
    state = pending_state(directory, started)
    pd.write_status(directory, state, started)  # but the status is 300 s old
    block = control.fleet_status()["device_pairing"]
    assert (block["state"], block["stale"]) == ("pending", True)
    assert pd.show(directory, time.time())[1] == pd.EXIT_STALE
    # The block carries the stale flag; the setup page hides the code on it.
    assert pairing_ui.BrowserPairing(directory, URL).status()["device"]["stale"] is True


def test_both_surfaces_read_the_configured_directory(
    tmp_path: Path, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    now = time.time()
    pd.write_status(directory, pending_state(directory, now), now)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    # A page built for another directory still shows the configured one, like fleet_status.
    page_device = pairing_ui.BrowserPairing(elsewhere, URL).status()["device"]
    assert page_device == control.fleet_status()["device_pairing"]
    assert page_device["user_code"] == "BCDF-GH23"
