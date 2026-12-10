"""Drive the browser setup script (pairing_ui.js) in Node against a stub DOM."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from bagel_mcp.sink.publish import pairing_ui

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")
SCRIPT = Path(pairing_ui.__file__).with_name("pairing_ui.js")
HARNESS = Path(__file__).with_name("_js") / "pairing_page.mjs"
PAIRING_ID = "pair_" + "a" * 32
CODE = PAIRING_ID + "." + "b" * 64
OTHER_ID = "pair_" + "c" * 32


def page(hash_: str, status: dict, actions: list[str] = ()) -> dict:
    output = subprocess.run(  # noqa: S603 -- fixed local node and test files
        [NODE, str(HARNESS), str(SCRIPT), hash_, json.dumps(status), json.dumps(list(actions))],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(output.stdout)


def starts(report: dict) -> list:
    return [r["body"] for r in report["requests"] if r["url"].endswith("/start")]


def test_code_link_never_starts_without_an_explicit_click() -> None:
    report = page("#code=" + CODE, {"status": "ready", "fleet_service": "fleet.example"})
    assert starts(report) == []
    assert report["view"]["connect"]["hidden"] is False
    assert report["view"]["review"]["hidden"] is False
    assert PAIRING_ID in report["view"]["pairing"]["text"]
    assert "fleet.example" in report["view"]["destination"]["text"]
    clicked = page("#code=" + CODE, {"status": "ready"}, ["connect"])
    assert starts(clicked) == [{"code": CODE}]


def test_token_leaves_the_address_bar_but_the_pairing_id_survives_reload() -> None:
    report = page("#code=" + CODE, {"status": "ready"})
    assert report["replaced"] == "/fleet/connect#pairing_id=" + PAIRING_ID
    assert "b" * 64 not in report["replaced"]
    reloaded = page("#pairing_id=" + PAIRING_ID, {"status": "paused"}, ["resume"])
    assert reloaded["replaced"] == "/fleet/connect#pairing_id=" + PAIRING_ID
    assert starts(reloaded) == [{"resume": True, "pairing_id": PAIRING_ID}]


def test_no_pairing_id_offers_no_retry() -> None:
    for hash_ in ("", "#pairing_id=bogus"):
        report = page(hash_, {"status": "error"}, ["resume"])
        assert starts(report) == []
        assert report["view"]["resume"]["hidden"] is True
        assert report["view"]["restart"]["hidden"] is False
        assert report["replaced"] == "/fleet/connect"


def test_status_for_another_attempt_is_not_shown_as_this_link() -> None:
    report = page(
        "#pairing_id=" + PAIRING_ID,
        {"status": "awaiting_confirmation", "pairing_id": OTHER_ID, "public_key_sha256": "f" * 64},
    )
    assert OTHER_ID in report["view"]["notice"]["text"]
    assert report["view"]["identity"]["hidden"] is True
    assert report["view"]["fingerprint"]["text"] == ""


def test_fleet_supplied_workspace_labels_are_shown() -> None:
    report = page(
        "#pairing_id=" + PAIRING_ID,
        {
            "status": "awaiting_confirmation",
            "pairing_id": PAIRING_ID,
            "workspace_name": "Acme Robotics",
            "asset_name": "rover-7",
        },
    )
    assert report["view"]["workspace"]["text"] == "Workspace: Acme Robotics · Robot: rover-7"


def test_stalled_attempt_offers_bound_retry_without_a_reload() -> None:
    stalled = {"status": "error", "pairing_id": PAIRING_ID}
    report = page("#code=" + CODE, stalled, ["connect", "tick"])
    assert report["view"]["resume"]["hidden"] is False
    assert report["view"]["connect"]["hidden"] is True
    retried = page("#code=" + CODE, stalled, ["connect", "tick", "resume"])
    assert starts(retried) == [{"code": CODE}, {"resume": True, "pairing_id": PAIRING_ID}]


def test_new_code_while_another_attempt_is_stalled_keeps_connect() -> None:
    report = page("#code=" + CODE, {"status": "paused", "pairing_id": OTHER_ID})
    assert report["view"]["resume"]["hidden"] is True
    assert report["view"]["connect"]["hidden"] is False


def test_connect_returns_when_another_active_attempt_stalls() -> None:
    # The code is stripped from the address bar on load, so a hidden Connect
    # that never returns would force the user to fetch a new link.
    other = [
        {"status": "connecting", "pairing_id": OTHER_ID},
        {"status": "paused", "pairing_id": OTHER_ID},
    ]
    busy = page("#code=" + CODE, other[:1])
    assert busy["view"]["connect"]["hidden"] is True
    stalled = page("#code=" + CODE, other, ["tick"])
    assert stalled["view"]["connect"]["hidden"] is False
    assert stalled["view"]["review"]["hidden"] is False
    clicked = page("#code=" + CODE, other, ["tick", "connect"])
    assert starts(clicked) == [{"code": CODE}]


def test_consent_text_names_everything_sent_to_the_fleet() -> None:
    text = SCRIPT.with_name("pairing_ui.html").read_text()
    for item in (
        "public key",
        "certificate request",
        "controller ID",
        "hostname",
        "operating system",
        "CPU architecture",
        "Bagel version and build",
        "container",
        "hardware manufacturer and serial number",
        "private key never leaves",
    ):
        assert item in text, item


DEVICE = {
    "state": "pending",
    "user_code": "BCDF-GH23",
    "fingerprint_display": "0123 4567 89ab cdef " * 3 + "0123 4567 89ab cdef",
    "public_key_sha256": "0123456789abcdef" * 4,
    "verification_uri": "https://fleet.example/robots",
    "expires_at": "2026-12-10T12:00:00Z",
    "updated_at": "2026-12-10T11:55:00Z",
    "stale": False,
}


def test_device_code_is_shown_when_device_pairing_has_one() -> None:
    report = page("", {"status": "ready", "device": DEVICE})
    assert report["view"]["device"]["hidden"] is False
    assert report["view"]["device-code"]["text"] == "BCDF-GH23"
    assert report["view"]["device-link"]["text"] == "Fleet page: https://fleet.example/robots"
    assert report["view"]["device-fingerprint"]["text"] == DEVICE["fingerprint_display"]


@pytest.mark.parametrize(
    "device",
    [
        None,
        {**DEVICE, "state": "backoff", "user_code": None, "verification_uri": None},
        {**DEVICE, "state": "enrolled", "user_code": None},
        {**DEVICE, "state": "none", "user_code": None, "fingerprint_display": None},
    ],
)
def test_device_section_stays_hidden_without_a_usable_code(device: dict | None) -> None:
    status = {"status": "ready"} | ({"device": device} if device is not None else {})
    report = page("", status)
    assert report["view"].get("device", {"hidden": True})["hidden"] is True
    assert report["view"].get("device-code", {"text": ""})["text"] == ""


def test_stale_device_status_shows_no_code() -> None:
    report = page("", {"status": "ready", "device": {**DEVICE, "stale": True}})
    assert report["view"]["device"]["hidden"] is True
    assert report["view"]["device-code"]["text"] == ""
