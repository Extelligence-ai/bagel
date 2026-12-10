"""Device-code pairing: envelopes, proofs, state persistence and transitions (dormant module)."""

import base64
import hashlib
import hmac
import json
import random
import stat
from pathlib import Path

import jsonschema
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from bagel_mcp.sink.publish import identity, pairing
from bagel_mcp.sink.publish import pairing_device as pd
from test.sink.publish.test_identity import _build_ca_and_robot_cert

URL = "https://fleet.example"
DEVICE_CODE = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
PAIRING_ID = "dpair_" + "2" * 32
NONCE = "eyJ2IjoxfQ.c2lnbmF0dXJl"  # framing only; the robot never decodes a nonce
NOW = 1_000_000.0
MONO_OFFSET = 990_000.0  # monotonic and wall readings differ, as they do in practice


BOOT = "11111111-2222-4333-8444-555555555555"
OTHER_BOOT = "99999999-8888-4777-8666-555555555555"


def at(
    wall: float,
    mono: float | None = None,
    boot: str | None = BOOT,
    process: str = "p1",
    source: str = pd.CLOCK_SOURCE_BOOTTIME,
) -> pd.Clock:
    return pd.Clock(
        wall=wall,
        mono=wall - MONO_OFFSET if mono is None else mono,
        boot_id=boot,
        process=process,
        source=source,
    )


FIXTURE = Path(__file__).parent / "_fixtures" / "device_pairing_v1.json"
# Pinned: the fixture is owned by the fleet service and copied byte for byte.
FIXTURE_SHA256 = "9bfaa82db0dd75a6dc8f37da69e6f567fe5044ba1d5cefd8788ed0d00314a899"
SCHEMA = FIXTURE.with_name("device_pairing_v1.schema.json")
SCHEMA_SHA256 = "dae9cb10d91b51123e455b5dbb56cd05a871bddbc1c17dc10a250b29cbe7ad2b"
# O11 fixture and schema: copied byte for byte from the private Extelligence-ai
# fleet-service extension repository (not named here: boundary rule), branch
# arunvenkatadri/device-pairing-o11-fixture-pin, commit
# a0dec34351512fadaf48af474ef22fbc6f058e4d (that commit contains only these
# two files). SHA-256: fixture bdf8a9c9...952a, schema aff6ee63...f364.
O11_FIXTURE = FIXTURE.with_name("device_pairing_o11.json")
O11_FIXTURE_SHA256 = "bdf8a9c9137a5269483b5c85d48817bbe161bfdf6e4418fbbe8dd91d977d952a"
O11_SCHEMA = FIXTURE.with_name("device_pairing_o11.schema.json")
O11_SCHEMA_SHA256 = "aff6ee63bdf7f2b59aeb6c2a0f9d924c292cbc647a406b81a3c8043a704ef364"


def half() -> float:
    return 0.5


@pytest.fixture
def keyed(tmp_path: Path) -> dict:
    return pd.new_attempt(tmp_path, URL)


def start_body(state: dict, **overrides: object) -> dict:
    body = {
        "pairing_id": PAIRING_ID,
        "device_code": DEVICE_CODE,
        "user_code": "BCDF-GH23",
        "public_key_sha256": state["public_key_sha256"],
        "verification_uri": "https://fleet.example/robots",
        "expires_in": 600,
        "interval": 5,
    }
    body.update(overrides)
    return body


@pytest.fixture
def waiting(keyed: dict) -> dict:
    return pd.parse_start_response(keyed, start_body(keyed), at(NOW))


def issued_fields(state: dict) -> dict:
    csr = x509.load_pem_x509_csr(state["csr_pem"].encode())
    cert, ca = _build_ca_and_robot_cert("tenant/robot", csr.public_key())
    return {
        "cert_pem": cert.decode(),
        "ca_pem": ca.decode(),
        "tenant": "tenant",
        "robot_id": "robot",
        "asset_id": "asset",
        "installation_id": "inst-1",
        "credential_generation": 1,
        "broker_url": "mqtts://fleet.example:8883",
        "expires_at": "2099-01-01T00:00:00Z",
    }


# -- shared fixture (wire pins v1) --------------------------------------------


@pytest.fixture(scope="module")
def vectors() -> dict:
    return json.loads(FIXTURE.read_bytes())


def test_fixture_is_the_pinned_copy() -> None:
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256


def test_fixture_key_is_marked_test_only(vectors: dict) -> None:
    assert "TEST ONLY" in vectors["warning"]


def test_poll_envelope_bytes_match_the_fixture(vectors: dict) -> None:
    body = {k: v for k, v in vectors["poll"]["body"].items() if k != "proof"}
    envelope = pd.poll_envelope(body)
    assert envelope == bytes.fromhex(vectors["poll"]["canonical_hex"])
    assert hashlib.sha256(envelope).hexdigest() == vectors["poll"]["canonical_sha256"]
    assert envelope == pd.canonical_json(vectors["poll"]["envelope"])


def test_historical_start_vector_is_pre_o11_and_never_built(vectors: dict) -> None:
    # The pinned start vector predates O11. Its signature still verifies over
    # its own canonical bytes (signature evidence only; never runtime
    # acceptance), but Bagel can no longer build a start envelope without a nonce.
    body = {k: v for k, v in vectors["start"]["body"].items() if k != "proof"}
    assert "nonce" not in body
    assert pd.canonical_json(vectors["start"]["envelope"]) == bytes.fromhex(
        vectors["start"]["canonical_hex"]
    )
    with pytest.raises(ValueError, match="contract"):
        pd.start_envelope(body)


@pytest.mark.parametrize("case", ["start", "poll"])
def test_fixture_signatures_verify_and_ours_verify_too(vectors: dict, case: str) -> None:
    public_key = serialization.load_pem_public_key(vectors["public_key_pem"].encode())
    message = bytes.fromhex(vectors[case]["canonical_hex"])
    assert pd.verify(public_key, message, vectors[case]["body"]["proof"])
    ours = pd.sign(vectors["private_key_pem"], message)
    assert pd.verify(public_key, message, ours)
    assert not pd.verify(public_key, message + b" ", ours)


def test_our_poll_body_reproduces_the_fixture_body(vectors: dict) -> None:
    start, poll = vectors["start"]["body"], vectors["poll"]["body"]
    public_key = serialization.load_pem_public_key(vectors["public_key_pem"].encode())
    state = {
        "private_key_pem": vectors["private_key_pem"],
        "request_id": start["request_id"],
        "csr_pem": start["csr_pem"],
        "discovery": start["discovery"],
        "pairing_id": poll["pairing_id"],
        "device_code": poll["device_code"],
        "public_key_sha256": pd.public_key_sha256(public_key),
    }
    request = pd.poll_request(state)
    assert {k: v for k, v in request.items() if k != "proof"} == {
        k: v for k, v in poll.items() if k != "proof"
    }
    assert list(request) == list(poll)
    assert pd.verify(public_key, pd.poll_envelope(poll), request["proof"])
    # The O11 start body is the historical one plus the nonce, in pinned order.
    started = pd.start_request(state, NONCE)
    assert {k: v for k, v in started.items() if k not in ("proof", "nonce")} == {
        k: v for k, v in start.items() if k != "proof"
    }
    assert list(started) == [
        "protocol_version",
        "request_id",
        "nonce",
        "csr_pem",
        "discovery",
        "proof",
    ]
    assert pd.verify(public_key, pd.start_envelope(started), started["proof"])


def test_fixture_identifiers_and_fingerprint_follow_the_pins(vectors: dict) -> None:
    start, poll = vectors["start"]["body"], vectors["poll"]["body"]
    assert pd.REQUEST_ID_RE.fullmatch(start["request_id"])
    assert pd.PAIRING_ID_RE.fullmatch(poll["pairing_id"])
    assert pd.DEVICE_CODE_RE.fullmatch(poll["device_code"])
    csr = x509.load_pem_x509_csr(start["csr_pem"].encode())
    assert pd.public_key_sha256(csr.public_key()) == poll["public_key_sha256"]
    assert start["csr_pem"].count("\n") > 1


def test_fixture_covers_the_agreed_edge_cases(vectors: dict) -> None:
    discovery = vectors["start"]["body"]["discovery"]
    hostname = discovery["hostname"]
    assert any(0x7F < ord(c) <= 0xFFFF for c in hostname)
    assert any(ord(c) > 0xFFFF for c in hostname)
    assert discovery["container"] is True
    assert discovery["hardware_manufacturer"] is None
    assert discovery["hardware_serial"] is None
    assert type(vectors["start"]["body"]["protocol_version"]) is int


def test_bagel_discovery_has_the_fixture_field_set(tmp_path: Path, vectors: dict) -> None:
    assert set(pairing.discover(tmp_path)) == set(vectors["start"]["body"]["discovery"])


@pytest.fixture(scope="module")
def schemas() -> dict:
    return json.loads(SCHEMA.read_bytes())


def test_schema_is_the_pinned_copy() -> None:
    assert hashlib.sha256(SCHEMA.read_bytes()).hexdigest() == SCHEMA_SHA256


@pytest.mark.parametrize("case", ["start", "poll"])
def test_fixture_bodies_conform_to_the_schema(vectors: dict, schemas: dict, case: str) -> None:
    jsonschema.Draft202012Validator.check_schema(schemas[case])
    jsonschema.validate(vectors[case]["body"], schemas[case])


@pytest.mark.parametrize("field", ["hardware_manufacturer", "hardware_serial"])
def test_schema_requires_the_nullable_hardware_fields(
    vectors: dict, schemas: dict, field: str
) -> None:
    body = json.loads(json.dumps(vectors["start"]["body"]))
    del body["discovery"][field]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(body, schemas["start"])


def test_bodies_bagel_builds_conform_to_the_schema(
    tmp_path: Path, schemas: dict, waiting: dict
) -> None:
    # The pinned schema predates O11, so only the poll body is checked here.
    jsonschema.validate(pd.poll_request(waiting), schemas["poll"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(pd.start_request(waiting, NONCE), schemas["start"])
    # The signed envelopes are those bodies minus proof plus the fixed domain.
    for body, build, domain in (
        (pd.start_request(waiting, NONCE), pd.start_envelope, pd.START_DOMAIN),
        (pd.poll_request(waiting), pd.poll_envelope, pd.POLL_DOMAIN),
    ):
        unsigned = {k: v for k, v in body.items() if k != "proof"}
        assert json.loads(build(unsigned)) == {**unsigned, "domain": domain}


# -- envelopes and proofs ---------------------------------------------------


def test_envelope_puts_the_domain_inside_the_json() -> None:
    envelope = pd.poll_envelope(
        {
            "protocol_version": 1,
            "pairing_id": PAIRING_ID,
            "device_code": DEVICE_CODE,
            "public_key_sha256": "f" * 64,
        }
    )
    assert envelope.startswith(b'{"device_code":')
    assert b'"domain":"bagel.pairing.device.poll.v1"' in envelope
    assert not envelope.endswith(b"\n")


@pytest.mark.parametrize("version", [True, "1", 1.0])
def test_envelope_requires_an_integer_version(version: object) -> None:
    body = {
        "protocol_version": version,
        "request_id": "0" * 32,
        "nonce": NONCE,
        "csr_pem": "x",
        "discovery": {},
    }
    with pytest.raises(ValueError, match="integer"):
        pd.start_envelope(body)


def test_envelope_refuses_fields_outside_the_contract() -> None:
    with pytest.raises(ValueError, match="contract"):
        pd._envelope(pd.START_SIGNED_FIELDS, {"protocol_version": 1})


def test_start_request_proof_verifies_and_carries_no_tenant(keyed: dict) -> None:
    request = pd.start_request(keyed, NONCE)
    assert set(request) == {
        "protocol_version",
        "request_id",
        "nonce",
        "csr_pem",
        "discovery",
        "proof",
    }
    assert pd.REQUEST_ID_RE.fullmatch(request["request_id"])
    csr = x509.load_pem_x509_csr(request["csr_pem"].encode())
    assert csr.is_signature_valid
    assert pd.verify(csr.public_key(), pd.start_envelope(request), request["proof"])


def test_proof_is_padded_standard_base64_der() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    for _ in range(20):
        proof = pd.sign(pem, b"m")
        assert len(proof) % 4 == 0
        assert "-" not in proof
        assert "_" not in proof
    assert not pd.verify(key.public_key(), b"m", "not base64!")


def test_sign_refuses_non_p256_keys() -> None:
    for key in (ec.generate_private_key(ec.SECP384R1()), rsa.generate_private_key(65537, 2048)):
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        with pytest.raises(ValueError, match="P-256"):
            pd.sign(pem, b"m")


def test_fingerprint_display_is_sixteen_lowercase_groups() -> None:
    shown = pd.format_fingerprint("0123456789abcdef" * 4)
    assert shown.split(" ") == ["0123", "4567", "89ab", "cdef"] * 4
    with pytest.raises(ValueError):
        pd.format_fingerprint("0123456789ABCDEF" * 4)


@pytest.mark.parametrize(
    ("code", "ok"),
    [
        ("BCDF-GH23", True),
        ("ZYXW-9876", True),
        ("bcdf-gh23", False),
        ("BCDFGH23", False),
        ("ABCD-EFGH", False),  # vowels
        ("BCD0-GH1J", False),  # 0 and 1 are not in the alphabet
        ("BCDF-GH23\x1b[2J", False),
        (None, False),
    ],
)
def test_user_code_shape(code: object, ok: bool) -> None:
    assert pd.valid_user_code(code) is ok


# -- state ------------------------------------------------------------------


def test_new_attempt_generates_p256_key_matching_fingerprint(keyed: dict) -> None:
    assert keyed["state"] == pd.KEYED
    key = serialization.load_pem_private_key(keyed["private_key_pem"].encode(), password=None)
    assert isinstance(key.curve, ec.SECP256R1)
    csr = x509.load_pem_x509_csr(keyed["csr_pem"].encode())
    assert pd.public_key_sha256(csr.public_key()) == keyed["public_key_sha256"]


def test_refresh_keeps_key_and_fingerprint_with_new_request_id(tmp_path: Path, keyed: dict) -> None:
    again = pd.new_attempt(tmp_path, URL, previous=keyed)
    assert again["public_key_sha256"] == keyed["public_key_sha256"]
    assert again["request_id"] != keyed["request_id"]
    other = pd.new_attempt(tmp_path, "https://other.example", previous=keyed)
    assert other["public_key_sha256"] != keyed["public_key_sha256"]


def test_new_attempt_refuses_insecure_service(tmp_path: Path) -> None:
    with pytest.raises(Exception, match="insecure"):
        pd.new_attempt(tmp_path, "http://fleet.example")


def test_state_round_trips_with_owner_only_permissions(tmp_path: Path, waiting: dict) -> None:
    assert pd.load_state(tmp_path) is None
    pd.save_state(tmp_path, waiting)
    assert stat.S_IMODE((tmp_path / pd.STATE_FILE).stat().st_mode) == 0o600
    assert pd.load_state(tmp_path) == waiting


@pytest.mark.parametrize("damage", ["not json", "[]", '{"state": "pending"}'])
def test_malformed_state_is_refused(tmp_path: Path, damage: str) -> None:
    (tmp_path / pd.STATE_FILE).write_text(damage)
    with pytest.raises(ValueError, match="unreadable"):
        pd.load_state(tmp_path)


def test_status_shows_public_fields_only(tmp_path: Path, waiting: dict) -> None:
    pd.write_status(tmp_path, waiting, now=NOW, pid=42)
    raw = (tmp_path / pd.STATUS_FILE).read_text()
    assert DEVICE_CODE not in raw
    assert PAIRING_ID not in raw
    assert "PRIVATE KEY" not in raw
    assert stat.S_IMODE((tmp_path / pd.STATUS_FILE).stat().st_mode) == 0o600
    status = pd.read_status(tmp_path)
    assert status is not None
    assert set(status) == set(pd.STATUS_KEYS)
    assert status["user_code"] == "BCDF-GH23"
    assert status["fingerprint_display"] == pd.format_fingerprint(waiting["public_key_sha256"])
    assert status["expires_at"] == pd.rfc3339(NOW + 600)
    assert status["updated_at"].endswith("Z")
    assert not pd.is_stale(status, NOW + pd.STALE_AFTER_S)
    assert pd.is_stale(status, NOW + pd.STALE_AFTER_S + 1)


@pytest.mark.parametrize(
    "shown", ["keyed", "backoff", "installing", "denied", "enrolled", "disabled"]
)
def test_status_outside_pending_shows_no_code(tmp_path: Path, waiting: dict, shown: str) -> None:
    pd.write_status(tmp_path, waiting, now=NOW, display_state=shown)
    status = pd.read_status(tmp_path)
    assert status is not None
    assert status["state"] == shown
    assert status["user_code"] is status["expires_at"] is status["verification_uri"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"user_code": "\x1b]0;x\x07"},
        {"public_key_sha256": "zz"},
        {"fingerprint_display": "0000"},
        {"device_code": DEVICE_CODE},
        {"state": "other"},
        {"updated_at": "yesterday"},
        {"verification_uri": "javascript:alert(1)"},
    ],
)
def test_status_file_is_read_as_untrusted(tmp_path: Path, waiting: dict, change: dict) -> None:
    pd.write_status(tmp_path, waiting, now=NOW)
    status = json.loads((tmp_path / pd.STATUS_FILE).read_text())
    status.update(change)
    (tmp_path / pd.STATUS_FILE).write_text(json.dumps(status))
    assert pd.read_status(tmp_path) is None


def test_issued_certificate_installs_through_existing_pairing_install(
    tmp_path: Path, waiting: dict
) -> None:
    issued = issued_fields(waiting)
    pd.validate_issued(issued)
    pairing.install(tmp_path, pd.install_pending(waiting), issued)
    assert identity.load_identity(tmp_path).robot == "tenant/robot"


@pytest.mark.parametrize("missing", pd.ISSUED_REQUIRED_FIELDS)
def test_incomplete_issued_response_retries_the_same_request(waiting: dict, missing: str) -> None:
    issued = issued_fields(waiting)
    del issued[missing]
    step = pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=issued), half)
    assert step.action == "poll"
    assert step.issued is None
    assert step.diagnostic == "incomplete issued response"
    assert step.state["pairing_id"] == waiting["pairing_id"]
    assert step.state["deadline_wall"] == waiting["deadline_wall"]


# -- responses ----------------------------------------------------------------


def test_start_response_becomes_waiting_state(keyed: dict, waiting: dict) -> None:
    assert waiting["state"] == pd.WAITING
    assert waiting["deadline_wall"] == NOW + 600
    assert waiting["request_id"] == keyed["request_id"]


@pytest.mark.parametrize(
    "override",
    [
        {"public_key_sha256": "0" * 64},
        {"device_code": "short"},
        {"user_code": "ABCD-EFGH"},
        {"verification_uri": "http://fleet.example/robots"},
        {"verification_uri": "javascript:alert(1)"},
        {"expires_in": 0},
        {"expires_in": 99999},
        {"interval": "5"},
        {"pairing_id": "pair_" + "2" * 32},
        {"pairing_id": "dpair_" + "G" * 32},
    ],
)
def test_bad_start_response_is_refused_without_echoing_it(keyed: dict, override: dict) -> None:
    with pytest.raises(pd.PairingProtocolError) as error:
        pd.parse_start_response(keyed, start_body(keyed, **override), at(NOW))
    assert DEVICE_CODE not in str(error.value)
    assert str(next(iter(override.values()))) not in str(error.value)


@pytest.mark.parametrize(
    ("status", "body", "headers", "kind", "retry_after"),
    [
        (200, {"status": "authorization_pending", "interval": 5}, {}, pd.PENDING, None),
        (200, {"status": "weird"}, {}, pd.PROTOCOL_ERROR, None),
        (400, {"error": "invalid_request"}, {}, pd.INVALID, None),
        (400, {"error": "expired_token"}, {}, pd.EXPIRED, None),
        (400, {"error": "access_denied"}, {}, pd.DENIED, None),
        (400, None, {}, pd.PROTOCOL_ERROR, None),
        (400, {"error": "weird"}, {}, pd.PROTOCOL_ERROR, None),
        (409, {"error": "pairing_conflict"}, {}, pd.CONFLICT, None),
        (429, {"error": "slow_down", "interval": 10}, {"Retry-After": "10"}, pd.SLOW_DOWN, 10.0),
        (429, {"error": "rate_limited"}, {"Retry-After": "30"}, pd.RATE_LIMITED, 30.0),
        (429, None, {"retry-after": "99999"}, pd.RATE_LIMITED, pd.RETRY_AFTER_CAP_S),
        (503, {"error": "temporarily_unavailable"}, {}, pd.UNAVAILABLE, None),
        (422, {"detail": "x"}, {}, pd.PROTOCOL_ERROR, None),
        (502, None, {"Retry-After": "5"}, pd.PROTOCOL_ERROR, 5.0),
        (409, {"error": "other"}, {}, pd.PROTOCOL_ERROR, None),
        (0, None, {}, pd.TRANSIENT, None),
    ],
)
def test_classify_follows_the_o5_table(
    status: int, body: object, headers: dict, kind: str, retry_after: float | None
) -> None:
    outcome = pd.classify(status, body, headers)
    assert outcome.kind == kind
    assert outcome.retry_after == retry_after


def test_classify_issued_carries_the_certificate_fields() -> None:
    outcome = pd.classify(200, {"status": "issued", "cert_pem": "C", "tenant": "t"})
    assert outcome.kind == pd.ISSUED
    assert outcome.issued == {"cert_pem": "C", "tenant": "t"}


# -- transitions -----------------------------------------------------------------


def test_accepted_start_polls_after_one_interval(keyed: dict) -> None:
    step = pd.after_start(keyed, 201, start_body(keyed), {}, at(NOW), half)
    assert (step.action, step.delay_s, step.state["state"]) == ("poll", 5.0, pd.WAITING)


def test_lost_start_response_retries_with_same_key_and_new_request(keyed: dict) -> None:
    step = pd.after_start(keyed, 0, None, {}, at(NOW), half)
    assert step.action == "start"
    assert step.state["public_key_sha256"] == keyed["public_key_sha256"]
    assert step.state["request_id"] != keyed["request_id"]
    assert pd.BACKOFF_BASE_S <= step.delay_s <= pd.BACKOFF_BASE_S + pd.TRANSPORT_BACKOFF_CAP_S


def test_start_backoff_grows_and_stays_capped(keyed: dict) -> None:
    state, delays = keyed, []
    for _ in range(12):
        step = pd.after_start(state, 400, {"error": "invalid_request"}, {}, at(NOW), lambda: 1.0)
        delays.append(step.delay_s)
        state = step.state
    assert delays == sorted(delays)
    assert delays[-1] == pd.BACKOFF_BASE_S + pd.BACKOFF_CAP_S


def test_rate_limited_start_obeys_retry_after(keyed: dict) -> None:
    step = pd.after_start(
        keyed, 429, {"error": "rate_limited"}, {"Retry-After": "40"}, at(NOW), half
    )
    assert step.delay_s >= 40


def test_conflict_keeps_key_and_stops_automatic_starts(keyed: dict) -> None:
    step = pd.after_start(keyed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half)
    assert (step.action, step.state["state"]) == ("stop", pd.STOPPED_CONFLICT)
    assert step.state["private_key_pem"] == keyed["private_key_pem"]
    assert step.state["request_id"] == keyed["request_id"]
    assert pd.resume(step.state, at(NOW + 3600), enrolled=False).action == "stop"
    with pytest.raises(ValueError, match="denied"):
        pd.deny_cleared(step.state)


def test_conflict_without_a_known_request_stays_stopped(keyed: dict) -> None:
    conflict = pd.after_start(keyed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half).state
    step = pd.recover_conflict(conflict)
    assert (step.action, step.state) == ("stop", conflict)


def test_conflict_recovery_resumes_the_known_request_and_installs(waiting: dict) -> None:
    # The pending request was approved, but the robot refreshed before seeing it.
    refreshed = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    # A 409 with a known request triggers exactly one automatic recovery poll.
    step = pd.after_start(refreshed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half)
    assert step.action == "poll"
    resumed = step.state
    assert resumed["state"] == pd.WAITING
    assert resumed["pairing_id"] == waiting["pairing_id"]
    assert resumed["device_code"] == waiting["device_code"]
    assert resumed["public_key_sha256"] == waiting["public_key_sha256"]
    # Past the pending lifetime the server decides (issued replay), not the clock.
    assert pd.resume(resumed, at(NOW + 3600), enrolled=False).action == "poll"
    issued = issued_fields(waiting)
    done = pd.after_poll(resumed, pd.Outcome(pd.ISSUED, issued=issued), half)
    assert (done.action, done.issued) == ("install", issued)
    assert "recovering" not in done.state


@pytest.mark.parametrize("terminal", [pd.EXPIRED, pd.DENIED, pd.INVALID])
def test_one_automatic_recovery_then_stop_for_local_recovery(waiting: dict, terminal: str) -> None:
    refreshed = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    auto = pd.after_start(refreshed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half)
    assert (auto.action, auto.state["recovering"]) == ("poll", True)
    assert auto.state["device_code"] == waiting["device_code"]
    stopped = pd.after_poll(auto.state, pd.Outcome(terminal), half)
    # No start, no rekey: stop and keep the evidence for explicit local recovery.
    assert (stopped.action, stopped.state["state"]) == ("stop", pd.STOPPED_CONFLICT)
    assert stopped.state["public_key_sha256"] == waiting["public_key_sha256"]
    assert stopped.state["last_request"]["pairing_id"] == waiting["pairing_id"]
    assert "recovering" not in stopped.state
    assert pd.resume(stopped.state, at(NOW + 10), enrolled=False).action == "stop"
    manual = pd.recover_conflict(stopped.state)
    assert manual.state["pairing_id"] == waiting["pairing_id"]


def test_saved_last_request_round_trips_and_is_never_shown(tmp_path: Path, waiting: dict) -> None:
    keyed_again = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    pd.save_state(tmp_path, keyed_again)
    assert pd.load_state(tmp_path) == keyed_again
    pd.write_status(tmp_path, keyed_again, now=NOW)
    assert DEVICE_CODE not in (tmp_path / pd.STATUS_FILE).read_text()
    broken = {**keyed_again, "last_request": {"pairing_id": "x"}}
    (tmp_path / pd.STATE_FILE).write_text(json.dumps(broken))
    with pytest.raises(ValueError, match="unreadable"):
        pd.load_state(tmp_path)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (1, True),
        (2_147_483_647, True),
        (0, False),
        (2_147_483_648, False),
        (-1, False),
        (True, False),
        (1.0, False),
        ("1", False),
        (None, False),
    ],
)
def test_credential_generation_is_a_strict_int32(waiting: dict, value: object, ok: bool) -> None:
    assert pd.valid_credential_generation(value) is ok
    issued = {**issued_fields(waiting), "credential_generation": value}
    if ok:
        assert (
            pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=issued), half).action == "install"
        )
    else:
        step = pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=issued), half)
        assert (step.action, step.issued) == ("poll", None)
        assert step.diagnostic == "incomplete issued response"


def test_protocol_error_retries_same_request_and_reports_sanitised_diagnostic(
    waiting: dict,
) -> None:
    outcome = pd.classify(422, {"detail": [{"input": DEVICE_CODE}]})
    step = pd.after_poll(waiting, outcome, half)
    assert step.action == "poll"
    assert step.diagnostic == "unexpected HTTP 422"
    assert DEVICE_CODE not in repr(outcome)
    assert step.state["pairing_id"] == waiting["pairing_id"]
    assert step.state["request_id"] == waiting["request_id"]
    assert step.state["deadline_wall"] == waiting["deadline_wall"]
    assert step.state["public_key_sha256"] == waiting["public_key_sha256"]
    unknown = pd.classify(200, {"status": "approved", "cert_pem": "partial"})
    assert unknown.issued is None
    assert pd.after_poll(waiting, unknown, half).action == "poll"


def test_protocol_errors_stop_at_expiry_and_hand_over_to_the_expiry_path(waiting: dict) -> None:
    state, now, polls = waiting, NOW + 5, 0
    while True:
        step = pd.resume(state, at(now), enrolled=False)
        if step.action != "poll":
            break
        assert now < waiting["deadline_wall"], "no poll dispatched at or after the deadline"
        polls += 1
        step = pd.after_poll(state, pd.classify(200, {"status": "weird"}), lambda: 1.0)
        assert step.action == "poll"
        assert step.state["deadline_wall"] == waiting["deadline_wall"]
        assert step.state["pairing_id"] == waiting["pairing_id"]
        state, now = step.state, now + step.delay_s
    assert step.action == "start"
    assert now >= waiting["deadline_wall"]
    assert polls > 1
    assert step.state["public_key_sha256"] == waiting["public_key_sha256"]
    assert step.state["last_request"]["pairing_id"] == waiting["pairing_id"]


def test_protocol_error_on_start_retries_with_the_same_key(keyed: dict) -> None:
    step = pd.after_start(keyed, 200, {"status": "weird"}, {}, at(NOW), half)
    assert step.action == "start"
    assert step.diagnostic == "unexpected status in a 200 response"
    assert step.state["public_key_sha256"] == keyed["public_key_sha256"]


def test_pending_keeps_polling_at_the_server_interval(waiting: dict) -> None:
    step = pd.after_poll(waiting, pd.Outcome(pd.PENDING, interval=7), half)
    assert (step.action, step.delay_s) == ("poll", 7.0)


def test_slow_down_adds_at_least_five_seconds_and_obeys_retry_after(waiting: dict) -> None:
    step = pd.after_poll(waiting, pd.Outcome(pd.SLOW_DOWN, interval=6), half)
    assert step.state["interval"] == 10
    step = pd.after_poll(waiting, pd.Outcome(pd.SLOW_DOWN, interval=20, retry_after=30), half)
    assert (step.state["interval"], step.delay_s) == (20, 30.0)
    slow = {**waiting, "interval": pd.MAX_INTERVAL_S}
    step = pd.after_poll(slow, pd.Outcome(pd.SLOW_DOWN), half)
    assert step.state["interval"] == pd.MAX_INTERVAL_S
    assert step.state["pairing_id"] == waiting["pairing_id"]


def test_pending_never_lowers_a_slowed_interval(waiting: dict) -> None:
    slowed = {**waiting, "interval": 15}
    step = pd.after_poll(slowed, pd.Outcome(pd.PENDING, interval=5), half)
    assert step.delay_s == 15.0


def test_expired_refreshes_with_the_same_key(waiting: dict) -> None:
    step = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half)
    assert step.action == "start"
    assert step.state["state"] == pd.KEYED
    assert step.state["public_key_sha256"] == waiting["public_key_sha256"]
    assert step.state["request_id"] != waiting["request_id"]
    assert "device_code" not in step.state
    assert "user_code" not in step.state


def test_invalid_poll_starts_over_with_backoff(waiting: dict) -> None:
    step = pd.after_poll(waiting, pd.Outcome(pd.INVALID), lambda: 1.0)
    assert step.action == "start"
    assert step.delay_s >= pd.BACKOFF_BASE_S
    assert step.state["failures"] == 1


@pytest.mark.parametrize("kind", [pd.RATE_LIMITED, pd.UNAVAILABLE, pd.TRANSIENT])
def test_nonterminal_failures_keep_the_same_request(waiting: dict, kind: str) -> None:
    step = pd.after_poll(waiting, pd.Outcome(kind, retry_after=30), half)
    assert step.action == "poll"
    assert step.delay_s >= 30
    assert step.state["pairing_id"] == waiting["pairing_id"]
    assert step.state["device_code"] == DEVICE_CODE


def test_issued_asks_the_caller_to_install(waiting: dict) -> None:
    issued = issued_fields(waiting)
    step = pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=issued), half)
    assert (step.action, step.issued) == ("install", issued)


def test_denial_stops_survives_restart_and_clears_only_explicitly(waiting: dict) -> None:
    step = pd.after_poll(waiting, pd.Outcome(pd.DENIED), half)
    assert (step.action, step.state["state"]) == ("stop", pd.STOPPED_DENIED)
    assert pd.resume(step.state, at(NOW + 1), enrolled=False).action == "stop"
    cleared = pd.deny_cleared(step.state)
    assert (cleared.action, cleared.state["state"]) == ("start", pd.KEYED)
    assert cleared.state["public_key_sha256"] == waiting["public_key_sha256"]


def test_restart_mid_poll_resumes_the_same_code(tmp_path: Path, waiting: dict) -> None:
    pd.save_state(tmp_path, waiting)
    step = pd.resume(pd.load_state(tmp_path), at(NOW + 30), enrolled=False)
    assert step.action == "poll"
    assert step.state["user_code"] == waiting["user_code"]
    assert step.state["device_code"] == DEVICE_CODE


def test_restart_after_expiry_refreshes(waiting: dict) -> None:
    step = pd.resume(waiting, at(waiting["deadline_wall"]), enrolled=False)
    assert step.action == "start"
    assert step.state["public_key_sha256"] == waiting["public_key_sha256"]


def test_restart_when_enrolled_by_any_path_stops(waiting: dict, keyed: dict) -> None:
    for state in (waiting, keyed):
        step = pd.resume(state, at(NOW), enrolled=True)
        assert (step.action, step.state["state"]) == ("stop", pd.ENROLLED)


def test_restart_before_start_starts(keyed: dict) -> None:
    assert pd.resume(keyed, at(NOW), enrolled=False).action == "start"


# -- shared NAT: many robots behind one IP ceiling -------------------------------


class FakeAdmission:
    """One per-IP poll ceiling per fixed minute window, like the fleet service's counter."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.window = -1
        self.used = 0

    def poll(self, now: float, approved: bool) -> pd.Outcome:
        window = int(now // 60)
        if window != self.window:
            self.window, self.used = window, 0
        if self.used >= self.limit:
            return pd.Outcome(pd.RATE_LIMITED, retry_after=float((window + 1) * 60 - now))
        self.used += 1
        if approved:
            issued = {**dict.fromkeys(pd.ISSUED_REQUIRED_FIELDS, "x"), "credential_generation": 1}
            return pd.Outcome(pd.ISSUED, issued=issued)
        return pd.Outcome(pd.PENDING, interval=5)


def test_shared_nat_saturation_keeps_requests_spreads_and_converges(keyed: dict) -> None:
    rng = random.Random(7).random  # noqa: S311 -- deterministic jitter, not crypto
    robots = []
    for n in range(40):
        state = pd.parse_start_response(
            keyed, start_body(keyed, pairing_id=f"dpair_{n:032x}"), at(NOW)
        )
        robots.append({"state": state, "at": NOW + 5, "issued": False, "delays": []})
    admission = FakeAdmission(limit=20)
    approve_at = NOW + 30
    starts = 0
    while not all(r["issued"] for r in robots):
        robot = min((r for r in robots if not r["issued"]), key=lambda r: r["at"])
        now = robot["at"]
        assert now < NOW + 600, "every robot converges before its code expires"
        step = pd.resume(robot["state"], at(now), enrolled=False)
        assert step.action == "poll"
        step = pd.after_poll(robot["state"], admission.poll(now, now >= approve_at), rng)
        if step.action == "start":
            starts += 1
        assert step.state["pairing_id"] == robot["state"]["pairing_id"]
        robot["delays"].append(step.delay_s)
        robot["state"], robot["at"] = step.state, now + step.delay_s
        robot["issued"] = step.action == "install"
    assert starts == 0
    limited = [d for r in robots for d in r["delays"] if d > 5]
    assert limited, "the ceiling was hit"
    assert len({round(d, 3) for d in limited}) > len(limited) // 2, "jitter spreads the retries"


def test_request_expiring_during_rate_limit_backoff_refreshes(waiting: dict) -> None:
    near_end = waiting["deadline_wall"] - 10
    step = pd.after_poll(waiting, pd.Outcome(pd.RATE_LIMITED, retry_after=120), half)
    assert step.action == "poll"
    wake = near_end + step.delay_s
    assert wake > waiting["deadline_wall"]
    refresh = pd.resume(step.state, at(wake), enrolled=False)
    assert refresh.action == "start"
    assert refresh.state["public_key_sha256"] == waiting["public_key_sha256"]
    assert refresh.state["request_id"] != waiting["request_id"]


def test_backoff_survives_a_very_long_outage(keyed: dict, waiting: dict) -> None:
    start = pd.after_start({**keyed, "failures": 5000}, 0, None, {}, at(NOW), lambda: 1.0)
    assert start.delay_s == pd.BACKOFF_BASE_S + pd.TRANSPORT_BACKOFF_CAP_S
    poll = pd.after_poll({**waiting, "failures": 5000}, pd.Outcome(pd.RATE_LIMITED), lambda: 1.0)
    assert poll.delay_s == waiting["interval"] + pd.BACKOFF_CAP_S


# -- exact pending deadline -------------------------------------------------------


def test_no_poll_at_or_after_the_deadline(waiting: dict) -> None:
    deadline = waiting["deadline_wall"]
    assert pd.resume(waiting, at(deadline - 0.001), enrolled=False).action == "poll"
    for wall in (deadline, deadline + 0.001, deadline + 3600):
        step = pd.resume(waiting, at(wall), enrolled=False)
        assert step.action == "start"
        assert step.state["public_key_sha256"] == waiting["public_key_sha256"]


@pytest.mark.parametrize(
    "outcome",
    [
        pd.Outcome(pd.RATE_LIMITED, retry_after=pd.RETRY_AFTER_CAP_S),
        pd.Outcome(pd.SLOW_DOWN, retry_after=599.0),
        pd.Outcome(pd.UNAVAILABLE),
        pd.Outcome(pd.PROTOCOL_ERROR, diagnostic="unexpected HTTP 418"),
    ],
)
def test_backoff_or_retry_after_past_the_deadline_never_polls(
    waiting: dict, outcome: pd.Outcome
) -> None:
    step = pd.after_poll({**waiting, "failures": 20}, outcome, lambda: 1.0)
    assert step.action == "poll"
    wake = NOW + 590 + step.delay_s
    assert wake >= waiting["deadline_wall"]
    assert pd.resume(step.state, at(wake), enrolled=False).action == "start"


def test_deadline_counts_from_send_not_receipt(keyed: dict) -> None:
    sent = at(NOW)
    # The 201 arrived 40 s later; the deadline still counts from the send.
    step = pd.after_start(keyed, 201, start_body(keyed), {}, sent, half)
    assert step.state["deadline_wall"] == sent.wall + 600
    assert step.state["deadline_mono"] == sent.mono + 600
    assert pd.resume(step.state, at(NOW + 600), enrolled=False).action == "start"


def test_restart_keeps_the_deadline_and_never_extends_it(tmp_path: Path, waiting: dict) -> None:
    pd.save_state(tmp_path, pd.resume(waiting, at(NOW + 300), enrolled=False).state)
    restored = pd.load_state(tmp_path)
    assert restored["deadline_wall"] == waiting["deadline_wall"]
    assert restored["deadline_mono"] == waiting["deadline_mono"]
    # Same boot, wall clock set back an hour: the monotonic deadline still holds.
    behind = at(NOW - 3600, mono=waiting["deadline_mono"], process="p2")
    assert pd.resume(restored, behind, enrolled=False).action == "start"
    # A process restart in the same boot keeps polling only until the deadline.
    same_boot = at(NOW + 400)
    assert pd.resume(restored, same_boot, enrolled=False).action == "poll"
    assert pd.resume(restored, at(NOW + 600), enrolled=False).action == "start"
    # After a reboot the elapsed time is unknown: with the wall clock set back
    # or not, the request is treated as expired instead of being extended.
    for wall in (NOW - 3600, NOW + 310):
        rebooted = at(wall, mono=5.0, boot=OTHER_BOOT, process="p2")
        step = pd.resume(restored, rebooted, enrolled=False)
        assert step.action == "start"
        assert step.state["public_key_sha256"] == waiting["public_key_sha256"]


def test_resume_raises_the_wall_high_water_mark_only(waiting: dict) -> None:
    forward = pd.resume(waiting, at(NOW + 100), enrolled=False).state
    assert forward["wall_high_water"] == NOW + 100
    back = pd.resume(forward, at(NOW, mono=NOW + 101 - MONO_OFFSET), enrolled=False)
    assert back.state["wall_high_water"] == NOW + 100
    assert back.state["deadline_wall"] == waiting["deadline_wall"]


def test_in_flight_issued_after_the_deadline_installs_only_when_valid(waiting: dict) -> None:
    late = pd.resume(waiting, at(waiting["deadline_wall"] + 5), enrolled=False)
    assert late.action == "start"  # no new poll would be dispatched now
    issued = issued_fields(waiting)
    step = pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=issued), half)
    assert (step.action, step.issued) == ("install", issued)
    assert step.state["deadline_wall"] == waiting["deadline_wall"]
    partial = {k: v for k, v in issued.items() if k != "ca_pem"}
    refused = pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=partial), half)
    assert (refused.action, refused.issued) == ("poll", None)
    assert (
        pd.resume(refused.state, at(waiting["deadline_wall"] + 5), enrolled=False).action == "start"
    )
    pending = pd.after_poll(waiting, pd.Outcome(pd.PENDING, interval=5), half)
    assert pending.state["deadline_wall"] == waiting["deadline_wall"]
    assert (
        pd.resume(pending.state, at(waiting["deadline_wall"] + 5), enrolled=False).action == "start"
    )


def test_conflict_recovery_is_bounded_by_the_recovery_window(waiting: dict) -> None:
    refreshed = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    resumed = pd.after_start(refreshed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half).state
    inside = waiting["deadline_wall"] + pd.RECOVERY_WINDOW_S - 1
    assert pd.resume(resumed, at(inside), enrolled=False).action == "poll"
    outside = pd.resume(
        resumed, at(waiting["deadline_wall"] + pd.RECOVERY_WINDOW_S), enrolled=False
    )
    assert (outside.action, outside.state["state"]) == ("stop", pd.STOPPED_CONFLICT)
    assert outside.state["public_key_sha256"] == waiting["public_key_sha256"]


def test_a_new_code_after_a_reboot_with_the_clock_set_back_is_usable(waiting: dict) -> None:
    rebooted = at(NOW - 3600, mono=5.0, boot=OTHER_BOOT, process="p2")
    keyed_again = pd.resume(waiting, rebooted, enrolled=False).state
    fresh = pd.after_start(keyed_again, 201, start_body(keyed_again), {}, rebooted, half)
    assert fresh.state["deadline_wall"] == NOW - 3600 + 600
    later = at(NOW - 3600 + 10, mono=15.0, boot=OTHER_BOOT, process="p2")
    assert pd.resume(fresh.state, later, enrolled=False).action == "poll"


@pytest.mark.parametrize("kind", [pd.RATE_LIMITED, pd.UNAVAILABLE, pd.TRANSIENT, pd.PROTOCOL_ERROR])
def test_conflict_recovery_survives_retryable_poll_failures(waiting: dict, kind: str) -> None:
    refreshed = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    resumed = pd.after_start(refreshed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half).state
    past_pending = at(waiting["deadline_wall"] + 3600)
    retry = pd.after_poll(resumed, pd.Outcome(kind, retry_after=30), half)
    assert retry.state["recovering"] is True
    again = pd.resume(retry.state, past_pending, enrolled=False)
    assert again.action == "poll"
    issued = issued_fields(waiting)
    done = pd.after_poll(again.state, pd.Outcome(pd.ISSUED, issued=issued), half)
    assert done.action == "install"
    assert "recovering" not in done.state


# -- monotonic continuity is proven by boot identity, never by value ordering -------


def test_reboot_with_more_uptime_than_the_old_high_expires(waiting: dict) -> None:
    uptime_beyond = waiting["mono_high_water"] + 50
    rebooted = at(NOW + 10, mono=uptime_beyond, boot=OTHER_BOOT, process="p2")
    step = pd.resume(waiting, rebooted, enrolled=False)
    assert step.action == "start"
    assert step.state["public_key_sha256"] == waiting["public_key_sha256"]


def test_same_boot_new_process_with_a_higher_monotonic_keeps_the_deadline(waiting: dict) -> None:
    restarted = at(NOW + 100, process="p2")
    step = pd.resume(waiting, restarted, enrolled=False)
    assert step.action == "poll"
    assert step.state["deadline_mono"] == waiting["deadline_mono"]
    assert pd.resume(step.state, at(NOW + 600, process="p2"), enrolled=False).action == "start"


def test_unknown_boot_identity_after_a_restart_expires(keyed: dict) -> None:
    sent = at(NOW, boot=None)
    pending = pd.after_start(keyed, 201, start_body(keyed), {}, sent, half).state
    # The same process can still poll its own fresh code: no start loop.
    assert pd.resume(pending, at(NOW + 10, boot=None), enrolled=False).action == "poll"
    restarted = at(NOW + 10, boot=None, process="p2")
    assert pd.resume(pending, restarted, enrolled=False).action == "start"


def test_changed_boot_and_clock_set_back_expires_without_a_start_loop(waiting: dict) -> None:
    rebooted = at(NOW - 7200, mono=3.0, boot=OTHER_BOOT, process="p2")
    refresh = pd.resume(waiting, rebooted, enrolled=False)
    assert refresh.action == "start"
    fresh = pd.after_start(refresh.state, 201, start_body(refresh.state), {}, rebooted, half)
    assert fresh.state["boot_id"] == OTHER_BOOT
    later = at(NOW - 7200 + 30, mono=33.0, boot=OTHER_BOOT, process="p2")
    assert pd.resume(fresh.state, later, enrolled=False).action == "poll"


def test_reboot_refresh_answered_by_409_recovers_instead_of_looping(waiting: dict) -> None:
    rebooted = at(NOW + 20, mono=1.0, boot=OTHER_BOOT, process="p2")
    refresh = pd.resume(waiting, rebooted, enrolled=False)
    assert refresh.action == "start"
    # Confirmation already won on the server: the start is answered 409.
    recovery = pd.after_start(refresh.state, 409, {"error": "pairing_conflict"}, {}, rebooted, half)
    assert (recovery.action, recovery.state["recovering"]) == ("poll", True)
    assert recovery.state["pairing_id"] == waiting["pairing_id"]
    # The recovery poll survives the reboot (wall-bounded), then installs.
    assert pd.resume(recovery.state, rebooted, enrolled=False).action == "poll"
    issued = issued_fields(waiting)
    done = pd.after_poll(recovery.state, pd.Outcome(pd.ISSUED, issued=issued), half)
    assert done.action == "install"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("11111111-2222-4333-8444-555555555555\n", "11111111-2222-4333-8444-555555555555"),
        ("", None),
        ("not-a-boot-id\n", None),
        (None, None),
    ],
)
def test_read_boot_id(tmp_path: Path, content: str | None, expected: str | None) -> None:
    path = tmp_path / "boot_id"
    if content is not None:
        path.write_text(content)
    assert pd.read_boot_id(path) == expected


def test_read_clock_carries_boot_and_process() -> None:
    first, second = pd.read_clock(), pd.read_clock()
    assert first.process == second.process
    assert second.mono >= first.mono
    assert first.boot_id == pd.read_boot_id()


# -- O11 nonce ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("nonce", "ok"),
    [
        (NONCE, True),
        ("a.b", True),
        ("a" * 255 + "." + "b" * 256, True),
        ("a" * 256 + "." + "b" * 256, False),  # 513 bytes
        ("ab", False),
        ("a.b.c", False),
        ("a=.b", False),  # padded
        ("a+/.b", False),  # standard base64
        (".b", False),
        ("a.b\n", False),
        (None, False),
    ],
)
def test_nonce_framing(nonce: object, ok: bool) -> None:
    assert pd.valid_nonce(nonce) is ok


def test_start_request_refuses_a_malformed_nonce(keyed: dict) -> None:
    with pytest.raises(ValueError, match="nonce"):
        pd.start_request(keyed, "not a nonce")


@pytest.mark.parametrize(
    ("status", "body", "headers", "kind"),
    [
        (200, {"nonce": NONCE, "expires_in": 300}, {}, None),
        (200, {"nonce": NONCE, "expires_in": 300.0}, {}, pd.PROTOCOL_ERROR),
        (200, {"nonce": NONCE, "expires_in": True}, {}, pd.PROTOCOL_ERROR),
        (200, {"nonce": NONCE, "expires_in": 600}, {}, pd.PROTOCOL_ERROR),
        (200, {"nonce": NONCE, "expires_in": 300, "extra": 1}, {}, pd.PROTOCOL_ERROR),
        (200, {"nonce": "bad", "expires_in": 300}, {}, pd.PROTOCOL_ERROR),
        (429, {"error": "rate_limited"}, {"Retry-After": "20"}, pd.RATE_LIMITED),
        (503, {"error": "temporarily_unavailable"}, {}, pd.UNAVAILABLE),
        (0, None, {}, pd.TRANSIENT),
        (404, None, {}, pd.PROTOCOL_ERROR),
        (501, None, {}, pd.PROTOCOL_ERROR),
        (400, {"error": "invalid_request"}, {}, pd.PROTOCOL_ERROR),
    ],
)
def test_nonce_response_table(status: int, body: object, headers: dict, kind: str | None) -> None:
    nonce, outcome = pd.parse_nonce_response(status, body, headers)
    if kind is None:
        assert (nonce, outcome) == (NONCE, None)
    else:
        assert nonce is None
        assert outcome.kind == kind
        assert NONCE not in (outcome.diagnostic or "")


@pytest.mark.parametrize("status", [404, 501, 200])
def test_no_nonce_never_falls_back_to_a_nonce_less_start(keyed: dict, status: int) -> None:
    _, outcome = pd.parse_nonce_response(status, {"nonce": "bad"}, {})
    step = pd.start_failed(keyed, outcome, half)
    assert step.action == "start"
    assert step.delay_s >= pd.BACKOFF_BASE_S
    with pytest.raises(ValueError):
        pd.start_request(step.state, None)  # type: ignore[arg-type]


def test_rate_limited_nonce_fetch_obeys_retry_after(keyed: dict) -> None:
    _, outcome = pd.parse_nonce_response(429, {"error": "rate_limited"}, {"Retry-After": "45"})
    step = pd.start_failed(keyed, outcome, half)
    assert step.delay_s >= 45
    assert step.state["public_key_sha256"] == keyed["public_key_sha256"]


def test_rejected_nonce_on_start_backs_off_then_restarts_fresh(keyed: dict) -> None:
    # Stale, reused or out-of-order nonces are a generic, non-terminal 400.
    step = pd.after_start(keyed, 400, {"error": "invalid_request"}, {}, at(NOW), lambda: 0.0)
    assert step.action == "start"
    assert step.delay_s >= pd.BACKOFF_BASE_S  # never an immediate refetch loop
    assert step.state["request_id"] != keyed["request_id"]
    assert step.state["public_key_sha256"] == keyed["public_key_sha256"]
    assert step.state["state"] == pd.KEYED


def test_nonce_never_reaches_state_or_status(tmp_path: Path, keyed: dict) -> None:
    body = pd.start_request(keyed, NONCE)
    step = pd.after_start(keyed, 201, start_body(keyed), {}, at(NOW), half)
    assert NONCE not in json.dumps(step.state)
    pd.save_state(tmp_path, step.state)
    pd.write_status(tmp_path, step.state, now=NOW)
    for name in (pd.STATE_FILE, pd.STATUS_FILE):
        assert NONCE not in (tmp_path / name).read_text()
    assert body["nonce"] == NONCE


# -- O11 shared fixture and schema (the current wire) ----------------------------


@pytest.fixture(scope="module")
def o11() -> dict:
    return json.loads(O11_FIXTURE.read_bytes())


@pytest.fixture(scope="module")
def o11_schemas() -> dict:
    return json.loads(O11_SCHEMA.read_bytes())


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def test_o11_files_are_the_pinned_copies(o11: dict) -> None:
    assert hashlib.sha256(O11_FIXTURE.read_bytes()).hexdigest() == O11_FIXTURE_SHA256
    assert hashlib.sha256(O11_SCHEMA.read_bytes()).hexdigest() == O11_SCHEMA_SHA256
    assert o11["historical_fixture_sha256"] == FIXTURE_SHA256
    assert "TEST ONLY" in o11["warning"]


def test_o11_start_envelope_bytes_match(o11: dict) -> None:
    body = {k: v for k, v in o11["start"]["body"].items() if k != "proof"}
    envelope = pd.start_envelope(body)
    assert envelope == bytes.fromhex(o11["start"]["canonical_hex"])
    assert hashlib.sha256(envelope).hexdigest() == o11["start"]["canonical_sha256"]
    assert envelope == pd.canonical_json(o11["start"]["envelope"])


def test_o11_start_signatures_verify(o11: dict, vectors: dict) -> None:
    # The O11 fixture reuses the historical TEST-ONLY P-256 key.
    public_key = serialization.load_pem_public_key(vectors["public_key_pem"].encode())
    message = bytes.fromhex(o11["start"]["canonical_hex"])
    assert pd.verify(public_key, message, o11["start"]["body"]["proof"])
    ours = pd.sign(vectors["private_key_pem"], message)
    assert pd.verify(public_key, message, ours)


def test_our_o11_start_body_reproduces_the_fixture(o11: dict, vectors: dict) -> None:
    expected = o11["start"]["body"]
    public_key = serialization.load_pem_public_key(vectors["public_key_pem"].encode())
    state = {
        "private_key_pem": vectors["private_key_pem"],
        "request_id": expected["request_id"],
        "csr_pem": expected["csr_pem"],
        "discovery": expected["discovery"],
    }
    body = pd.start_request(state, expected["nonce"])
    # JSON member order is not significant; the signed bytes are canonical.
    assert {k: v for k, v in body.items() if k != "proof"} == {
        k: v for k, v in expected.items() if k != "proof"
    }
    assert pd.verify(public_key, bytes.fromhex(o11["start"]["canonical_hex"]), body["proof"])


def test_o11_poll_is_unchanged_from_v1(o11: dict, vectors: dict) -> None:
    assert o11["poll"] == vectors["poll"]
    body = {k: v for k, v in o11["poll"]["body"].items() if k != "proof"}
    assert pd.poll_envelope(body) == bytes.fromhex(o11["poll"]["canonical_hex"])


def test_o11_nonce_framing_and_test_only_hmac(o11: dict, o11_schemas: dict) -> None:
    nonce = o11["nonce"]
    token = nonce["token"]
    assert pd.valid_nonce(token)
    assert o11["start"]["body"]["nonce"] == token
    claims_segment, mac_segment = token.split(".")
    claims_bytes = _b64url_decode(claims_segment)
    assert claims_bytes == pd.canonical_json(nonce["claims"])
    jsonschema.validate(nonce["claims"], o11_schemas["nonce"])
    hmac_input = b"bagel.pairing.device.nonce.v1\n" + claims_bytes
    assert hmac_input == bytes.fromhex(nonce["hmac_input_hex"])
    mac = hmac.new(bytes.fromhex(nonce["key_hex"]), hmac_input, hashlib.sha256).digest()
    assert _b64url_decode(mac_segment) == mac
    assert "=" not in token


def test_o11_bodies_conform_to_the_schema(o11: dict, o11_schemas: dict, waiting: dict) -> None:
    for case in ("start", "poll"):
        jsonschema.Draft202012Validator.check_schema(o11_schemas[case])
        jsonschema.validate(o11[case]["body"], o11_schemas[case])
    token = o11["nonce"]["token"]
    jsonschema.validate(pd.start_request(waiting, token), o11_schemas["start"])
    jsonschema.validate(pd.poll_request(waiting), o11_schemas["poll"])
    historical = {k: v for k, v in o11["start"]["body"].items() if k != "nonce"}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(historical, o11_schemas["start"])


def test_o11_strict_integer_negatives_are_rejected_at_runtime(o11: dict, keyed: dict) -> None:
    body = {k: v for k, v in o11["start"]["body"].items() if k != "proof"}
    for value in o11["strict_integer_negative_values"]:
        with pytest.raises(ValueError, match="integer"):
            pd.start_envelope({**body, "protocol_version": value})
        for field in ("interval", "expires_in"):
            with pytest.raises(pd.PairingProtocolError):
                pd.parse_start_response(keyed, start_body(keyed, **{field: value}), at(NOW))
        assert (
            pd.classify(200, {"status": "authorization_pending", "interval": value}).interval
            is None
        )
    for value in o11["credential_generation_negative_values"]:
        assert not pd.valid_credential_generation(value)


# -- round-5 review fixes ----------------------------------------------------------


@pytest.mark.parametrize("bad", [{"interval": "5"}, {"device_code": "short"}, {}])
def test_malformed_201_is_a_retryable_protocol_error(keyed: dict, bad: dict) -> None:
    body = start_body(keyed, **bad) if bad else "not json"
    step = pd.after_start(keyed, 201, body, {}, at(NOW), half)
    assert step.action == "start"
    assert step.diagnostic == "malformed start response"
    assert step.delay_s >= pd.BACKOFF_BASE_S
    assert step.state["public_key_sha256"] == keyed["public_key_sha256"]


@pytest.mark.parametrize("body", [None, {"error": "weird"}, "<html>bad gateway</html>"])
def test_unlabelled_400_on_poll_keeps_the_live_request(waiting: dict, body: object) -> None:
    step = pd.after_poll(waiting, pd.classify(400, body), half)
    assert step.action == "poll"
    assert step.state["pairing_id"] == waiting["pairing_id"]
    assert step.state["deadline_wall"] == waiting["deadline_wall"]
    assert step.delay_s >= waiting["interval"]


def test_labelled_invalid_request_on_poll_still_starts_over(waiting: dict) -> None:
    step = pd.after_poll(waiting, pd.classify(400, {"error": "invalid_request"}), half)
    assert step.action == "start"


def test_409_on_poll_is_a_protocol_error(waiting: dict) -> None:
    step = pd.after_poll(waiting, pd.classify(409, {"error": "pairing_conflict"}), half)
    assert (step.action, step.diagnostic) == ("poll", "unexpected HTTP 409")


def test_409_without_a_known_request_stops_without_polling(keyed: dict) -> None:
    step = pd.after_start(keyed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half)
    assert (step.action, step.state["state"]) == ("stop", pd.STOPPED_CONFLICT)


def test_new_attempt_keeps_recovery_evidence_and_ignores_a_trailing_slash(
    tmp_path: Path, waiting: dict
) -> None:
    again = pd.new_attempt(tmp_path, URL + "/", previous=waiting)
    assert again["public_key_sha256"] == waiting["public_key_sha256"]
    assert again["last_request"]["pairing_id"] == waiting["pairing_id"]
    assert again["wall_high_water"] == waiting["wall_high_water"]
    assert again["enroll_url"] == URL
    upper = pd.new_attempt(tmp_path, "HTTPS://Fleet.Example//", previous=waiting)
    assert upper["public_key_sha256"] == waiting["public_key_sha256"]


def test_new_attempt_refuses_a_conflict_or_a_silent_service_change(
    tmp_path: Path, waiting: dict, keyed: dict
) -> None:
    conflict = pd.after_start(keyed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half).state
    with pytest.raises(ValueError, match="recover_conflict"):
        pd.new_attempt(tmp_path, URL, previous=conflict)
    denied = pd.after_poll(waiting, pd.Outcome(pd.DENIED), half).state
    with pytest.raises(ValueError, match="deny_cleared"):
        pd.new_attempt(tmp_path, URL, previous=denied)
    with pytest.raises(ValueError, match="another service"):
        pd.new_attempt(tmp_path, "https://other.example", previous=waiting)


def test_no_secret_in_repr_str_or_logs(waiting: dict, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    issued = issued_fields(waiting)
    steps = [
        pd.Step(waiting, "poll", 5.0),
        pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=issued), half),
        pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half),
    ]
    outcome = pd.Outcome(pd.ISSUED, issued=issued)
    with caplog.at_level(logging.DEBUG):
        for step in steps:
            logging.getLogger("pairing-test").debug("step %s %r", step, step)
        logging.getLogger("pairing-test").debug("outcome %r", outcome)
        logging.getLogger("pairing-test").debug("state %s", pd.redacted(waiting))
    texts = [repr(s) for s in steps] + [str(s) for s in steps] + [repr(outcome), caplog.text]
    for text in texts:
        assert DEVICE_CODE not in text
        assert "PRIVATE KEY" not in text
        assert NONCE not in text


def test_device_pairing_lock_admits_one_holder(tmp_path: Path) -> None:
    from filelock import Timeout

    first = pd.acquire_lock(tmp_path)
    try:
        with pytest.raises(Timeout):
            pd.acquire_lock(tmp_path)
    finally:
        first.release()
    pd.acquire_lock(tmp_path).release()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("30", 30.0),
        (" 45 ", 45.0),
        ("1200", pd.RETRY_AFTER_CAP_S),
        ("0", 0.0),
        ("nan", None),
        ("inf", None),
        ("1_0", None),
        ("1.5", None),
        ("-5", None),
        ("", None),
        ("Wed, 09 Dec 2026 12:00:30 GMT", 30.0),  # HTTP-date, 30 s after now
        ("Wed, 09 Dec 2026 11:59:00 GMT", 0.0),  # in the past
        ("Wed, 09 Dec 2026 13:00:00 GMT", pd.RETRY_AFTER_CAP_S),
        ("not a date", None),
    ],
)
def test_retry_after_parsing(value: str, expected: float | None) -> None:
    import datetime

    now = datetime.datetime(2026, 12, 9, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
    outcome = pd.classify(429, {"error": "rate_limited"}, {"Retry-After": value}, now_wall=now)
    assert outcome.retry_after == expected


def test_http_date_retry_after_needs_a_clock() -> None:
    headers = {"Retry-After": "Wed, 09 Dec 2026 12:00:30 GMT"}
    assert pd.classify(429, {"error": "rate_limited"}, headers).retry_after is None


def test_retry_after_is_clamped_to_the_remaining_lifetime(waiting: dict) -> None:
    outcome = pd.classify(429, {"error": "rate_limited"}, {"Retry-After": "600"})
    now = at(waiting["deadline_wall"] - 100)
    step = pd.after_poll(waiting, outcome, lambda: 0.0, now=now)
    assert step.delay_s == 100.0
    assert pd.resume(step.state, at(waiting["deadline_wall"]), enrolled=False).action == "start"
    unclamped = pd.after_poll(waiting, outcome, lambda: 0.0)
    assert unclamped.delay_s == pd.RETRY_AFTER_CAP_S


def test_device_pairing_transaction_admits_one_writer(tmp_path: Path, keyed: dict) -> None:
    from filelock import Timeout

    pd.save_state(tmp_path, keyed)
    actions = []
    with pd.transaction(tmp_path) as box:
        # A second writer cannot even read-modify-write the same state.
        with pytest.raises(Timeout), pd.transaction(tmp_path):
            actions.append("second")
        step = pd.resume(box[0], at(NOW), enrolled=False)
        actions.append(step.action)
        box[0] = step.state
    assert actions == ["start"]
    assert pd.load_state(tmp_path) == keyed


def test_concurrent_writers_never_lose_last_request(tmp_path: Path, waiting: dict) -> None:
    import threading

    from filelock import Timeout

    keyed_again = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    pd.save_state(tmp_path, keyed_again)
    barrier = threading.Barrier(4)
    results: list[str] = []

    def writer() -> None:
        barrier.wait()
        try:
            with pd.transaction(tmp_path) as box:
                step = pd.after_start(box[0], 0, None, {}, at(NOW), half)
                box[0] = step.state
                results.append("wrote")
        except Timeout:
            results.append("locked out")

    threads = [threading.Thread(target=writer) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert "wrote" in results
    saved = pd.load_state(tmp_path)
    assert saved["last_request"]["pairing_id"] == waiting["pairing_id"]
    assert saved["public_key_sha256"] == waiting["public_key_sha256"]


@pytest.mark.parametrize("interval", ["5", 5.0, True, None, 0, 301])
def test_pending_with_a_non_integer_interval_is_a_protocol_error(
    waiting: dict, interval: object
) -> None:
    body = {"status": "authorization_pending", "interval": interval}
    if interval is None:
        del body["interval"]
    outcome = pd.classify(200, body)
    assert outcome.kind == pd.PROTOCOL_ERROR
    step = pd.after_poll(waiting, outcome, half)
    assert (step.action, step.state["pairing_id"]) == ("poll", waiting["pairing_id"])


def test_slow_down_with_a_non_integer_interval_is_a_protocol_error() -> None:
    outcome = pd.classify(429, {"error": "slow_down", "interval": "10"})
    assert outcome.kind == pd.PROTOCOL_ERROR


@pytest.mark.parametrize("version", [0, 2, -1])
def test_protocol_version_must_be_exactly_one(version: int) -> None:
    body = {
        "protocol_version": version,
        "request_id": "0" * 32,
        "nonce": NONCE,
        "csr_pem": "x",
        "discovery": {},
    }
    with pytest.raises(ValueError, match="integer 1"):
        pd.start_envelope(body)


@pytest.mark.parametrize(
    "uri",
    [
        "http://fleet.example/robots",
        "http://10.0.0.5/robots",
        "https://fl\u00e9et.example/robots",
        "https://user@fleet.example/robots",
        "https:///robots",
        "ftp://fleet.example/robots",
    ],
)
def test_verification_uri_must_be_https_with_an_ascii_host(keyed: dict, uri: str) -> None:
    step = pd.after_start(keyed, 201, start_body(keyed, verification_uri=uri), {}, at(NOW), half)
    assert step.action == "start"
    assert step.diagnostic == "malformed start response"


@pytest.mark.parametrize(
    "damage",
    [
        {"failures": "x"},
        {"failures": -1},
        {"wall_high_water": "y"},
        {"mono_high_water": None},
        {"recovering": "yes"},
        {"discovery": ["not", "a", "dict"]},
        {"discovery": {"hostname": 5}},
        {"interval": 0},
        {"public_key_sha256": "short"},
    ],
)
def test_load_state_type_checks_every_field(tmp_path: Path, waiting: dict, damage: dict) -> None:
    (tmp_path / pd.STATE_FILE).write_text(json.dumps({**waiting, **damage}))
    with pytest.raises(ValueError, match="unreadable"):
        pd.load_state(tmp_path)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_load_state_rejects_non_finite_numbers(
    tmp_path: Path, waiting: dict, constant: str
) -> None:
    raw = json.dumps({**waiting, "wall_high_water": 1.5}).replace("1.5", constant)
    (tmp_path / pd.STATE_FILE).write_text(raw)
    with pytest.raises(ValueError, match="unreadable"):
        pd.load_state(tmp_path)


def test_409_on_poll_is_a_retryable_protocol_error_on_the_same_request(waiting: dict) -> None:
    for _ in range(3):  # however many arrive, never a stop or an automatic start
        step = pd.after_poll(waiting, pd.classify(409, {"error": "pairing_conflict"}), half)
        assert (step.action, step.diagnostic) == ("poll", "unexpected HTTP 409")
        assert step.state["pairing_id"] == waiting["pairing_id"]
        assert step.state["deadline_wall"] == waiting["deadline_wall"]
        assert "recovering" not in step.state
        waiting = step.state


@pytest.mark.parametrize(
    "reply",
    [
        pd.Outcome(pd.PENDING, interval=5),
        pd.Outcome(pd.SLOW_DOWN, interval=10),
    ],
)
def test_409_on_poll_never_extends_the_pending_deadline(waiting: dict, reply: pd.Outcome) -> None:
    seen = pd.after_poll(waiting, pd.classify(409, {"error": "pairing_conflict"}), half)
    assert pd.resume(seen.state, at(waiting["deadline_wall"]), enrolled=False).action == "start"
    after = pd.after_poll(seen.state, reply, half)
    assert "recovering" not in after.state
    # After "still pending", the deadline refreshes: never a 24 h poll.
    step = pd.resume(after.state, at(waiting["deadline_wall"] + 1), enrolled=False)
    assert step.action == "start"
    assert step.state["public_key_sha256"] == waiting["public_key_sha256"]
    # The Retry-After lifetime clamp still applies.
    limited = pd.classify(429, {"error": "rate_limited"}, {"Retry-After": "600"})
    now = at(waiting["deadline_wall"] - 50)
    clamped = pd.after_poll(seen.state, limited, lambda: 0.0, now=now)
    assert clamped.delay_s == 50.0


def test_409_during_start_conflict_recovery_keeps_recovering(waiting: dict) -> None:
    refreshed = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    recovery = pd.after_start(refreshed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half)
    step = pd.after_poll(recovery.state, pd.classify(409, {"error": "pairing_conflict"}), half)
    assert (step.action, step.state["recovering"]) == ("poll", True)


def test_status_file_holds_no_secret_after_any_transition(tmp_path: Path, waiting: dict) -> None:
    for outcome in (pd.Outcome(pd.PENDING, interval=5), pd.Outcome(pd.EXPIRED)):
        step = pd.after_poll(waiting, outcome, half)
        pd.write_status(tmp_path, step.state, now=NOW)
        raw = (tmp_path / pd.STATUS_FILE).read_text()
        assert DEVICE_CODE not in raw
        assert "PRIVATE KEY" not in raw
        assert NONCE not in raw


@pytest.mark.parametrize(
    "value",
    [
        "9" * 400,  # float(int()) would overflow
        "9" * 5000,  # int() would hit the 4300-digit limit
        "12345678901",  # 11 digits: over the bound
        "\u0663\u0660",  # Arabic-Indic digits
        "\uff13\uff10",  # fullwidth digits
    ],
)
def test_retry_after_rejects_huge_and_non_ascii_numbers(value: str) -> None:
    outcome = pd.classify(429, {"error": "rate_limited"}, {"Retry-After": value})
    assert outcome.retry_after is None
    assert outcome.kind == pd.RATE_LIMITED


def test_ten_digit_retry_after_is_clamped() -> None:
    outcome = pd.classify(429, {"error": "rate_limited"}, {"Retry-After": "9999999999"})
    assert outcome.retry_after == pd.RETRY_AFTER_CAP_S


def test_http_date_retry_after_on_a_start_429_is_honoured(keyed: dict) -> None:
    import datetime

    sent_wall = datetime.datetime(2026, 12, 9, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
    headers = {"Retry-After": "Wed, 09 Dec 2026 12:05:00 GMT"}
    step = pd.after_start(
        keyed, 429, {"error": "rate_limited"}, headers, at(sent_wall), lambda: 0.0
    )
    assert step.delay_s == 300.0


def test_http_date_retry_after_on_a_nonce_429_is_honoured() -> None:
    import datetime

    now = datetime.datetime(2026, 12, 9, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
    headers = {"Retry-After": "Wed, 09 Dec 2026 12:02:00 GMT"}
    nonce, outcome = pd.parse_nonce_response(429, {"error": "rate_limited"}, headers, now)
    assert nonce is None
    assert (outcome.kind, outcome.retry_after) == (pd.RATE_LIMITED, 120.0)


# -- slice 2a ------------------------------------------------------------------


def test_forward_wall_step_in_the_same_boot_does_not_expire_early(waiting: dict) -> None:
    # An NTP step of +1 h, ten monotonic seconds after the start.
    stepped = at(NOW + 3600, mono=waiting["deadline_mono"] - 590)
    step = pd.resume(waiting, stepped, enrolled=False)
    assert step.action == "poll"
    # The wall mark rose only by monotonic elapsed time plus slack.
    assert step.state["wall_high_water"] <= NOW + 10 + pd.WALL_SLACK_S


def test_genuine_elapse_still_expires_after_a_forward_wall_step(waiting: dict) -> None:
    stepped = pd.resume(waiting, at(NOW + 3600, mono=waiting["deadline_mono"] - 590), False)
    expired = at(NOW + 3600 + 600, mono=waiting["deadline_mono"])
    assert pd.resume(stepped.state, expired, enrolled=False).action == "start"


def test_reboot_still_expires_after_a_forward_wall_step(waiting: dict) -> None:
    rebooted = at(NOW + 3600, mono=5.0, boot=OTHER_BOOT, process="p2")
    assert pd.resume(waiting, rebooted, enrolled=False).action == "start"


def test_wall_mark_still_tracks_real_time(waiting: dict) -> None:
    later = at(NOW + 100)  # wall and monotonic advance together
    assert pd.resume(waiting, later, enrolled=False).state["wall_high_water"] == NOW + 100


def test_recovery_window_expiry_keeps_the_request_as_last_request(waiting: dict) -> None:
    refreshed = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), half).state
    recovering = pd.after_start(
        refreshed, 409, {"error": "pairing_conflict"}, {}, at(NOW), half
    ).state
    outside = at(waiting["deadline_wall"] + pd.RECOVERY_WINDOW_S)
    step = pd.resume(recovering, outside, enrolled=False)
    assert (step.action, step.state["state"]) == ("stop", pd.STOPPED_CONFLICT)
    assert step.state["last_request"]["pairing_id"] == waiting["pairing_id"]
    assert step.state["last_request"]["device_code"] == waiting["device_code"]
    for field in ("pairing_id", "device_code", "user_code", "deadline_wall", "recovering"):
        assert field not in step.state
    assert pd.recover_conflict(step.state).state["pairing_id"] == waiting["pairing_id"]


def test_new_identity_directory_is_created_0700_with_a_0600_lock(tmp_path: Path) -> None:
    directory = tmp_path / "identity"
    lock = pd.acquire_lock(directory)
    try:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE((directory / pd.LOCK_FILE).stat().st_mode) == 0o600
    finally:
        lock.release()


def test_existing_directory_is_never_chmodded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "identity"
    directory.mkdir()
    directory.chmod(0o755)  # a mount owned by another uid: chmod would fail

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(Path, "chmod", refuse)
    lock = pd.acquire_lock(directory)
    lock.release()
    monkeypatch.undo()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o755


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777])
def test_group_or_other_writable_directory_is_refused_clearly(tmp_path: Path, mode: int) -> None:
    directory = tmp_path / "identity"
    directory.mkdir()
    directory.chmod(mode)
    try:
        with pytest.raises(pd.UnsafeIdentityDirectoryError, match="group or other"):
            pd.acquire_lock(directory)
        assert not (directory / pd.LOCK_FILE).exists()
        assert stat.S_IMODE(directory.stat().st_mode) == mode
    finally:
        directory.chmod(0o700)


def test_held_lock_must_belong_to_the_same_directory(tmp_path: Path, keyed: dict) -> None:
    one, other = tmp_path / "one", tmp_path / "two"
    with pd.hold(one) as held:
        with (
            pytest.raises(ValueError, match="not this identity directory"),
            pd.transaction(other, held=held),
        ):
            pass
        with pd.transaction(one, held=held) as box:
            assert box[0] is None


class _FakeTime:
    def __init__(self, boottime: float | None, monotonic: float, fail: bool = False) -> None:
        if boottime is not None:
            self.CLOCK_BOOTTIME = 7
        self._boottime, self._monotonic, self._fail = boottime, monotonic, fail

    def clock_gettime(self, clock_id: int) -> float:
        if self._fail:
            raise OSError("unsupported")
        assert clock_id == 7
        return self._boottime

    def monotonic(self) -> float:
        return self._monotonic


@pytest.mark.parametrize(
    ("fake", "expected"),
    [
        (_FakeTime(boottime=500.0, monotonic=100.0), (500.0, pd.CLOCK_SOURCE_BOOTTIME)),
        (_FakeTime(boottime=None, monotonic=100.0), (100.0, pd.CLOCK_SOURCE_MONOTONIC)),
        (_FakeTime(boottime=500.0, monotonic=100.0, fail=True), (100.0, "monotonic")),
    ],
)
def test_monotonic_reading_prefers_boottime(fake: _FakeTime, expected: tuple) -> None:
    assert pd.monotonic_reading(fake) == expected


def test_read_clock_records_its_source() -> None:
    clock = pd.read_clock()
    assert clock.source in pd.CLOCK_SOURCES
    assert clock.source == pd.monotonic_reading()[1]


def _started(keyed: dict, source: str) -> dict:
    sent = at(NOW, source=source)
    return pd.after_start(keyed, 201, start_body(keyed), {}, sent, half).state


def test_request_records_its_clock_source_and_anchor(keyed: dict) -> None:
    state = _started(keyed, pd.CLOCK_SOURCE_MONOTONIC)
    assert state["clock_source"] == pd.CLOCK_SOURCE_MONOTONIC
    assert (state["anchor_wall"], state["anchor_mono"]) == (NOW, NOW - MONO_OFFSET)


def test_boottime_request_ignores_a_forward_ntp_step(keyed: dict) -> None:
    state = _started(keyed, pd.CLOCK_SOURCE_BOOTTIME)
    stepped = at(NOW + 3600, mono=NOW - MONO_OFFSET + 10)
    assert pd.resume(state, stepped, enrolled=False).action == "poll"


def test_fallback_request_expires_at_the_wall_deadline_after_a_suspend(keyed: dict) -> None:
    state = _started(keyed, pd.CLOCK_SOURCE_MONOTONIC)
    mono_start = NOW - MONO_OFFSET
    # Suspend for 600 s: the fallback monotonic clock advances 0, the wall 600.
    resumed = at(NOW + 600, mono=mono_start, source=pd.CLOCK_SOURCE_MONOTONIC)
    step = pd.resume(state, resumed, enrolled=False)
    assert step.action == "start"
    # Even a wall reading one second short is enough once marks were raised.
    early = at(NOW + 599, mono=mono_start, source=pd.CLOCK_SOURCE_MONOTONIC)
    seen = pd.resume(state, early, enrolled=False).state
    assert seen["wall_high_water"] == NOW + 599  # unclamped on the fallback
    later = at(NOW + 1, mono=mono_start, source=pd.CLOCK_SOURCE_MONOTONIC)  # wall stepped back
    assert pd.resume(seen, later, enrolled=False).action == "poll"
    assert pd.resume(seen, at(NOW + 600, mono=mono_start, source="monotonic"), False).action == (
        "start"
    )


def test_boottime_request_expires_after_the_same_suspend(keyed: dict) -> None:
    state = _started(keyed, pd.CLOCK_SOURCE_BOOTTIME)
    # CLOCK_BOOTTIME itself advances through the suspend.
    resumed = at(NOW + 600, mono=NOW - MONO_OFFSET + 600)
    assert pd.resume(state, resumed, enrolled=False).action == "start"


def test_another_clock_source_is_not_continuity(keyed: dict) -> None:
    state = _started(keyed, pd.CLOCK_SOURCE_BOOTTIME)
    other = at(NOW + 10, source=pd.CLOCK_SOURCE_MONOTONIC)
    assert pd.resume(state, other, enrolled=False).action == "start"


def test_wall_slack_never_accumulates(keyed: dict) -> None:
    state = _started(keyed, pd.CLOCK_SOURCE_BOOTTIME)
    mono = NOW - MONO_OFFSET
    for step in range(1000):
        # Zero monotonic time elapsed; the wall clock keeps jumping forward.
        state = pd.resume(state, at(NOW + 100 * (step + 1), mono=mono), enrolled=False).state
    assert state["wall_high_water"] <= NOW + pd.WALL_SLACK_S
    assert state["wall_high_water"] == NOW + pd.WALL_SLACK_S


def test_hold_excludes_other_holders_and_reuses_for_transactions(
    tmp_path: Path, keyed: dict
) -> None:
    from filelock import Timeout

    pd.save_state(tmp_path, keyed)
    with pd.hold(tmp_path) as held:
        with pytest.raises(Timeout), pd.hold(tmp_path):
            pass
        with pytest.raises(Timeout), pd.transaction(tmp_path):
            pass
        with pd.transaction(tmp_path, held=held) as box:
            box[0] = {**box[0], "failures": 3}
        # The worker's lock is still held after its own transaction.
        with pytest.raises(Timeout), pd.hold(tmp_path):
            pass
    assert pd.load_state(tmp_path)["failures"] == 3
    with pd.hold(tmp_path):
        pass


def test_transaction_saves_nothing_when_the_caller_raises(tmp_path: Path, keyed: dict) -> None:
    pd.save_state(tmp_path, keyed)
    with pytest.raises(RuntimeError), pd.transaction(tmp_path) as box:
        box[0] = {**box[0], "failures": 9}
        raise RuntimeError
    assert pd.load_state(tmp_path) == keyed


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant", 7),
        ("tenant", ""),
        ("robot_id", ["r"]),
        ("cert_pem", b"PEM"),
        ("broker_url", {"u": 1}),
        ("asset_id", 1.5),
        ("installation_id", True),
        ("expires_at", 2099),
        ("ca_pem", ""),
        ("renew_url", 443),
    ],
)
def test_issued_fields_are_type_checked(waiting: dict, field: str, value: object) -> None:
    issued = {**issued_fields(waiting), field: value}
    with pytest.raises(pd.PairingProtocolError, match="wrong type"):
        pd.validate_issued(issued)
    step = pd.after_poll(waiting, pd.Outcome(pd.ISSUED, issued=issued), half)
    assert (step.action, step.issued) == ("poll", None)
