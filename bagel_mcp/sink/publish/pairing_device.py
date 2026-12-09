"""Device-code pairing (method A): wire format, persisted state and transitions.

Dormant: nothing imports this module yet. It holds the robot side of the
device-code flow as pure functions (envelopes, proofs, response validation,
state transitions) plus durable state-file I/O. The worker, settings flag,
CLI and display surfaces come later and drive these functions.

Contract-pinned values ("wire pins v1") live together under "Contract
constants" so a contract change is a one-line edit there.

Secrets: ``device_code`` and the private key are stored only in
``STATE_FILE`` (0600). ``status_fields`` is the only view meant for display
and carries neither. Error messages are fixed strings: they never echo
request or response bodies.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import hashlib
import json
import pathlib
import random
import re
import secrets
from collections.abc import Callable, Mapping

# --------------------------------------------------------------------------
# Contract constants (wire pins v1)
# --------------------------------------------------------------------------

PROTOCOL_VERSION = 1

# O1/O2: the domain is a JSON key inside the canonical JSON (no prefix line).
# The HTTP bodies carry the signed fields except ``domain``, plus ``proof``.
START_DOMAIN = "bagel.pairing.device.start.v1"
POLL_DOMAIN = "bagel.pairing.device.poll.v1"
# O11: the start body and envelope carry a server-issued nonce.
START_SIGNED_FIELDS = (
    "domain",
    "protocol_version",
    "request_id",
    "nonce",
    "csr_pem",
    "discovery",
)
POLL_SIGNED_FIELDS = (
    "domain",
    "protocol_version",
    "pairing_id",
    "device_code",
    "public_key_sha256",
)
# O3: UTF-8, no BOM, no trailing newline.
CANONICAL_JSON = {"sort_keys": True, "separators": (",", ":"), "ensure_ascii": True}
# O3: proofs are DER ECDSA P-256/SHA-256 in padded standard base64
# (not base64url, not raw r||s); see ``sign``.

REQUEST_ID_RE = re.compile(r"[0-9a-f]{32}")  # 16 random bytes, lowercase hex
PAIRING_ID_RE = re.compile(r"dpair_[0-9a-f]{32}")
DEVICE_CODE_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # 32 random bytes, unpadded base64url

# O8: eight characters from this alphabet, always returned as XXXX-XXXX.
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXYZ23456789"
USER_CODE_RE = re.compile(f"[{USER_CODE_ALPHABET}]{{4}}-[{USER_CODE_ALPHABET}]{{4}}")

# O9: SHA-256 of DER SubjectPublicKeyInfo, 64 lowercase hex; displayed as
# 16 groups of four separated by one ASCII space, no prefix, never truncated.
FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")
FINGERPRINT_GROUP = 4
FINGERPRINT_SEPARATOR = " "

START_PATH = "/v1/pairing/device"
NONCE_PATH = "/v1/pairing/device/nonce"

# O11: two unpadded base64url segments joined by one dot, at most 512 ASCII
# bytes. Otherwise opaque: the robot never decodes it or judges freshness.
NONCE_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
NONCE_MAX_LENGTH = 512
NONCE_EXPIRES_IN_S = 300
POLL_PATH = "/v1/pairing/device/poll"

# O5: poll success statuses (HTTP 200) and error discriminators.
PENDING = "authorization_pending"
ISSUED = "issued"
SLOW_DOWN = "slow_down"  # 429
RATE_LIMITED = "rate_limited"  # 429
EXPIRED = "expired_token"  # 400
DENIED = "access_denied"  # 400: denied, cancelled, superseded, recovery ended
INVALID = "invalid_request"  # 400
CONFLICT = "pairing_conflict"  # 409 on start: key already approved/issued
UNAVAILABLE = "temporarily_unavailable"  # 503
TRANSIENT = "transient"  # robot-side: transport failure (no HTTP response)
PROTOCOL_ERROR = "protocol_error"  # robot-side: unknown 200 status or undocumented HTTP status
SLOW_DOWN_INCREMENT_S = 5

# O7: issued response; existing install fields plus asset_id,
# installation_id and credential_generation. renew_url stays optional.
ISSUED_REQUIRED_FIELDS = (
    "cert_pem",
    "ca_pem",
    "broker_url",
    "tenant",
    "robot_id",
    "asset_id",
    "installation_id",
    "credential_generation",
    "expires_at",
)

# Integration clarification (a): strict JSON integer, informational only.
CREDENTIAL_GENERATION_MAX = 2_147_483_647

MAX_EXPIRES_IN_S = 3600
MAX_INTERVAL_S = 300
MAX_URI_LENGTH = 512

# --------------------------------------------------------------------------
# Robot-side policy
# --------------------------------------------------------------------------

STATE_FILE = "pairing-device.json"
STATUS_FILE = "pairing-device-status.json"
LOCK_FILE = ".pairing-device.lock"

BACKOFF_BASE_S = 10.0
BACKOFF_CAP_S = 300.0
TRANSPORT_BACKOFF_CAP_S = 60.0
RETRY_AFTER_CAP_S = 600.0
# The bounded recovery path for an approved/issued request (not a grace
# period for pending requests, which have none).
RECOVERY_WINDOW_S = 86_400.0
_BACKOFF_MAX_EXPONENT = 16  # 10 s * 2**16 is far above every cap

# Persisted states.
KEYED = "keyed"  # key exists; a start is due
WAITING = "pending"  # start accepted; polling
STOPPED_DENIED = "denied"  # needs explicit local action
STOPPED_CONFLICT = "conflict"  # start got 409: key kept, automatic starts stopped
ENROLLED = "enrolled"  # terminal; caller deletes state
STATES = (KEYED, WAITING, STOPPED_DENIED, STOPPED_CONFLICT, ENROLLED)
# States the status file may show (the worker adds the transient ones).
DISPLAY_STATES = (
    "disabled",
    KEYED,
    WAITING,
    "installing",
    ENROLLED,
    STOPPED_DENIED,
    STOPPED_CONFLICT,
    "backoff",
)
# The last accepted request, kept across refreshes so a conflict can resume it.
_REQUEST_FIELDS = (
    "pairing_id",
    "device_code",
    "user_code",
    "verification_uri",
    "interval",
    "deadline_wall",
    "deadline_mono",
    "boot_id",
    "process",
)


@dataclasses.dataclass(frozen=True)
class Clock:
    """One reading of the clocks, plus what makes the monotonic value comparable.

    A monotonic value is only comparable with one from the same boot.
    ``boot_id`` is the kernel's boot identity, or None when none can be read.
    ``process`` identifies this process, which proves continuity on its own.
    """

    wall: float
    mono: float
    boot_id: str | None
    process: str


BOOT_ID_PATH = pathlib.Path("/proc/sys/kernel/random/boot_id")
_BOOT_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PROCESS = secrets.token_hex(16)


def read_boot_id(path: pathlib.Path = BOOT_ID_PATH) -> str | None:
    """Return the Linux boot identity, or None if missing, unreadable or malformed."""
    try:
        value = path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value if _BOOT_ID_RE.fullmatch(value) else None


def read_clock() -> Clock:
    """Read the clocks for a pending-deadline decision."""
    import time

    return Clock(time.time(), time.monotonic(), read_boot_id(), _PROCESS)


STATUS_KEYS = (
    "state",
    "user_code",
    "fingerprint_display",
    "public_key_sha256",
    "verification_uri",
    "expires_at",
    "updated_at",
    "request_id",
    "pid",
)
STALE_AFTER_S = 180


class PairingProtocolError(ValueError):
    """A server response violated the contract. The message is fixed and safe to print."""


# --------------------------------------------------------------------------
# Envelopes and proofs
# --------------------------------------------------------------------------


def canonical_json(value: Mapping) -> bytes:
    """Serialise exactly as the contract's canonical JSON."""
    return json.dumps(value, **CANONICAL_JSON).encode()


def _envelope(fields: tuple[str, ...], values: Mapping) -> bytes:
    if set(values) != set(fields):
        raise ValueError("envelope fields do not match the contract")
    if type(values["protocol_version"]) is not int:
        raise ValueError("protocol_version must be an integer")
    return canonical_json(values)


def start_envelope(body: Mapping) -> bytes:
    """Bytes the start proof signs, rebuilt from an HTTP start body."""
    fields = {key: body[key] for key in START_SIGNED_FIELDS if key != "domain" and key in body}
    return _envelope(START_SIGNED_FIELDS, {"domain": START_DOMAIN, **fields})


def poll_envelope(body: Mapping) -> bytes:
    """Bytes the poll proof signs, rebuilt from an HTTP poll body."""
    fields = {key: body[key] for key in POLL_SIGNED_FIELDS if key != "domain" and key in body}
    return _envelope(POLL_SIGNED_FIELDS, {"domain": POLL_DOMAIN, **fields})


def sign(private_key_pem: str | bytes, message: bytes) -> str:
    """Sign ``message`` with the robot key: padded base64 of a DER ECDSA signature."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    if isinstance(private_key_pem, str):
        private_key_pem = private_key_pem.encode()
    key = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise ValueError("device pairing requires a P-256 key")
    return base64.b64encode(key.sign(message, ec.ECDSA(hashes.SHA256()))).decode()


def verify(public_key: object, message: bytes, proof: str) -> bool:
    """Check a proof (used by tests and fakes; the robot never verifies its own)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        signature = base64.b64decode(proof, validate=True)
        public_key.verify(signature, message, ec.ECDSA(hashes.SHA256()))  # type: ignore[attr-defined]
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


def public_key_sha256(public_key: object) -> str:
    """SHA-256 of the DER SubjectPublicKeyInfo, lowercase hex."""
    from cryptography.hazmat.primitives import serialization

    der = public_key.public_bytes(  # type: ignore[attr-defined]
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).hexdigest()


def format_fingerprint(fingerprint: str) -> str:
    """Group a 64-hex fingerprint for display (O9)."""
    if not FINGERPRINT_RE.fullmatch(fingerprint):
        raise ValueError("invalid fingerprint")
    return FINGERPRINT_SEPARATOR.join(
        fingerprint[i : i + FINGERPRINT_GROUP] for i in range(0, 64, FINGERPRINT_GROUP)
    )


def valid_user_code(value: object) -> bool:
    """Whether ``value`` is a displayable user code (O8)."""
    return isinstance(value, str) and USER_CODE_RE.fullmatch(value) is not None


def rfc3339(epoch_s: float) -> str:
    """Format as UTC with second precision and a ``Z`` suffix."""
    moment = datetime.datetime.fromtimestamp(int(epoch_s), tz=datetime.UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


_KEY_FIELDS = ("enroll_url", "private_key_pem", "csr_pem", "discovery", "public_key_sha256")


def new_attempt(directory: pathlib.Path, enroll_url: str, previous: dict | None = None) -> dict:
    """Return a ``KEYED`` state with a fresh request_id.

    Keeps the key, CSR and discovery of ``previous`` so a refreshed code shows
    the same fingerprint; generates them otherwise. Nothing is sent.
    """
    from bagel_mcp.sink.publish import identity, pairing

    identity._validate_enroll_url(enroll_url)
    if previous is not None and previous.get("enroll_url") == enroll_url:
        keep = {key: previous[key] for key in _KEY_FIELDS}
    else:
        from cryptography.hazmat.primitives import serialization

        key_pem, csr_pem = identity.generate_key_and_csr()
        key = serialization.load_pem_private_key(key_pem, password=None)
        keep = {
            "enroll_url": enroll_url,
            "private_key_pem": key_pem.decode(),
            "csr_pem": csr_pem.decode(),
            "discovery": pairing.discover(directory),
            "public_key_sha256": public_key_sha256(key.public_key()),
        }
    return {**keep, "state": KEYED, "request_id": secrets.token_hex(16), "failures": 0}


def save_state(directory: pathlib.Path, state: dict) -> None:
    """Durably write the secret state file (0600)."""
    from bagel_mcp.sink.publish import pairing

    pairing._durable_write(directory / STATE_FILE, json.dumps(state).encode(), mode=0o600)


def load_state(directory: pathlib.Path) -> dict | None:
    """Load the state file; ``None`` if absent. Raises ValueError if malformed."""
    path = directory / STATE_FILE
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError("unreadable device pairing state") from exc
    required = (
        "state",
        "enroll_url",
        "request_id",
        "private_key_pem",
        "csr_pem",
        "public_key_sha256",
    )
    if (
        not isinstance(state, dict)
        or state.get("state") not in STATES
        or not all(isinstance(state.get(key), str) for key in required)
        or not REQUEST_ID_RE.fullmatch(state["request_id"])
        or (state["state"] == WAITING and not _valid_pending(state))
        or ("last_request" in state and not _valid_pending(state["last_request"]))
    ):
        raise ValueError("unreadable device pairing state")
    return state


def _valid_pending(state: dict) -> bool:
    return (
        isinstance(state.get("pairing_id"), str)
        and PAIRING_ID_RE.fullmatch(state["pairing_id"]) is not None
        and isinstance(state.get("device_code"), str)
        and DEVICE_CODE_RE.fullmatch(state["device_code"]) is not None
        and valid_user_code(state.get("user_code"))
        and type(state.get("interval")) is int
        and all(_is_number(state.get(key)) for key in ("deadline_wall", "deadline_mono"))
        and (state.get("boot_id") is None or isinstance(state["boot_id"], str))
        and isinstance(state.get("process"), str)
    )


def _is_number(value: object) -> bool:
    return type(value) in (int, float)


def status_fields(
    state: dict, now: float, display_state: str | None = None, pid: int | None = None
) -> dict:
    """Public, displayable fields only: never ``device_code`` or the key."""
    shown = display_state or state["state"]
    if shown not in DISPLAY_STATES:
        raise ValueError("unknown display state")
    pending = shown == WAITING
    return {
        "state": shown,
        "user_code": state.get("user_code") if pending else None,
        "fingerprint_display": format_fingerprint(state["public_key_sha256"]),
        "public_key_sha256": state["public_key_sha256"],
        "verification_uri": state.get("verification_uri") if pending else None,
        "expires_at": rfc3339(state["deadline_wall"]) if pending else None,
        "updated_at": rfc3339(now),
        "request_id": state["request_id"],
        "pid": pid,
    }


def write_status(
    directory: pathlib.Path,
    state: dict,
    now: float,
    display_state: str | None = None,
    pid: int | None = None,
) -> None:
    """Write the public status file read by display surfaces."""
    from bagel_mcp.sink.publish import identity

    fields = status_fields(state, now, display_state, pid)
    identity._atomic_write(directory / STATUS_FILE, json.dumps(fields).encode(), mode=0o600)


def _parse_rfc3339(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        return None
    try:
        parsed = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return parsed.replace(tzinfo=datetime.UTC)


def read_status(directory: pathlib.Path) -> dict | None:
    """Read the status file as untrusted input; ``None`` if absent or invalid."""
    try:
        status = json.loads((directory / STATUS_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(status, dict) or set(status) != set(STATUS_KEYS):
        return None
    fingerprint = status["public_key_sha256"]
    pending = status["state"] == WAITING
    if not (
        status["state"] in DISPLAY_STATES
        and isinstance(fingerprint, str)
        and FINGERPRINT_RE.fullmatch(fingerprint) is not None
        and status["fingerprint_display"] == format_fingerprint(fingerprint)
        and _parse_rfc3339(status["updated_at"]) is not None
    ):
        return None
    if pending:
        valid = (
            valid_user_code(status["user_code"])
            and _valid_uri(status["verification_uri"])
            and _parse_rfc3339(status["expires_at"]) is not None
        )
    else:
        valid = all(status[key] is None for key in ("user_code", "verification_uri", "expires_at"))
    return status if valid else None


def is_stale(status: dict, now: float) -> bool:
    """Whether the writer has not refreshed the status file for ``STALE_AFTER_S``."""
    updated = _parse_rfc3339(status.get("updated_at"))
    return updated is None or now - updated.timestamp() > STALE_AFTER_S


def install_pending(state: dict) -> dict:
    """Return the ``pending`` shape ``pairing.install`` consumes."""
    return {
        "url": state["enroll_url"],
        "private_key_pem": state["private_key_pem"],
        "public_key_sha256": state["public_key_sha256"],
    }


# --------------------------------------------------------------------------
# Requests and responses
# --------------------------------------------------------------------------


def valid_nonce(value: object) -> bool:
    """Whether ``value`` has the O11 nonce framing (two base64url segments, <= 512 bytes)."""
    return (
        isinstance(value, str)
        and len(value) <= NONCE_MAX_LENGTH
        and NONCE_RE.fullmatch(value) is not None
    )


def parse_nonce_response(
    http_status: int, body: object, headers: Mapping[str, str] | None = None
) -> tuple[str | None, Outcome | None]:
    """Return ``(nonce, None)`` for a valid 200, else ``(None, Outcome)`` for after_start.

    The nonce is fetched immediately before each start, held only in memory,
    and never persisted, logged or displayed. 404/501 and malformed replies are
    protocol errors: there is no fallback to a nonce-less start.
    """
    if http_status == 200:  # noqa: PLR2004 -- protocol status code
        if (
            isinstance(body, dict)
            and set(body) == {"nonce", "expires_in"}
            and valid_nonce(body["nonce"])
            and type(body["expires_in"]) is int
            and body["expires_in"] == NONCE_EXPIRES_IN_S
        ):
            return body["nonce"], None
        return None, Outcome(PROTOCOL_ERROR, diagnostic="malformed nonce response")
    outcome = classify(http_status, body, headers)
    if outcome.kind not in (RATE_LIMITED, UNAVAILABLE, TRANSIENT):
        outcome = Outcome(
            PROTOCOL_ERROR,
            retry_after=outcome.retry_after,
            diagnostic=f"unexpected nonce HTTP {http_status}",
        )
    return None, outcome


def start_request(state: dict, nonce: str) -> dict:
    """Build the start body: signed fields minus ``domain``, plus proof; no tenant or asset."""
    if not valid_nonce(nonce):
        raise ValueError("invalid nonce")
    body = {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": state["request_id"],
        "nonce": nonce,
        "csr_pem": state["csr_pem"],
        "discovery": state["discovery"],
    }
    body["proof"] = sign(state["private_key_pem"], start_envelope(body))
    return body


def poll_request(state: dict) -> dict:
    """Build the poll body for a ``WAITING`` state."""
    body = {
        "protocol_version": PROTOCOL_VERSION,
        "pairing_id": state["pairing_id"],
        "device_code": state["device_code"],
        "public_key_sha256": state["public_key_sha256"],
    }
    body["proof"] = sign(state["private_key_pem"], poll_envelope(body))
    return body


def _bounded_int(value: object, maximum: int) -> bool:
    return type(value) is int and 0 < value <= maximum


def _valid_uri(value: object) -> bool:
    from bagel_mcp.sink.publish import identity

    return (
        isinstance(value, str)
        and len(value) <= MAX_URI_LENGTH
        and value.isprintable()
        and value.startswith(("https://", "http://"))
        and identity._url_passes_scheme_gate(value)
    )


def parse_start_response(state: dict, body: object, sent: Clock) -> dict:
    """Validate a 201 start body and return the ``WAITING`` state to persist.

    ``sent`` is read immediately BEFORE the start request was dispatched, so
    the local deadline is never later than the server's.
    """
    if not isinstance(body, dict):
        raise PairingProtocolError("Malformed pairing start response.")
    if body.get("public_key_sha256") != state["public_key_sha256"]:
        raise PairingProtocolError("Pairing service reported a different public key.")
    if not (
        isinstance(body.get("pairing_id"), str)
        and PAIRING_ID_RE.fullmatch(body["pairing_id"])
        and isinstance(body.get("device_code"), str)
        and DEVICE_CODE_RE.fullmatch(body["device_code"])
        and valid_user_code(body.get("user_code"))
        and _valid_uri(body.get("verification_uri"))
        and _bounded_int(body.get("expires_in"), MAX_EXPIRES_IN_S)
        and _bounded_int(body.get("interval"), MAX_INTERVAL_S)
    ):
        raise PairingProtocolError("Malformed pairing start response.")
    return {
        **state,
        "state": WAITING,
        "pairing_id": body["pairing_id"],
        "device_code": body["device_code"],
        "user_code": body["user_code"],
        "verification_uri": body["verification_uri"],
        "interval": body["interval"],
        "deadline_wall": sent.wall + body["expires_in"],
        "deadline_mono": sent.mono + body["expires_in"],
        # The marks belong to this request's lifetime, which starts at ``sent``.
        "wall_high_water": sent.wall,
        "mono_high_water": sent.mono,
        "boot_id": sent.boot_id,
        "process": sent.process,
        "failures": 0,
    }


def valid_credential_generation(value: object) -> bool:
    """Strict integer in [1, 2**31 - 1]; never a bool, float, string or null."""
    return type(value) is int and 1 <= value <= CREDENTIAL_GENERATION_MAX


def validate_issued(issued: Mapping) -> None:
    """Check the O7 field set; ``pairing.install`` does the certificate checks."""
    if any(issued.get(key) is None for key in ISSUED_REQUIRED_FIELDS):
        raise PairingProtocolError("Issued pairing response is incomplete.")
    if not valid_credential_generation(issued["credential_generation"]):
        raise PairingProtocolError("Issued pairing response has an invalid credential generation.")


@dataclasses.dataclass(frozen=True)
class Outcome:
    """A classified start or poll HTTP result."""

    kind: str  # an O5 discriminator, TRANSIENT or PROTOCOL_ERROR
    interval: int | None = None
    retry_after: float | None = None
    issued: dict | None = None
    # Sanitised, fixed text for PROTOCOL_ERROR; never a body or server-chosen value.
    diagnostic: str | None = None


def _retry_after(headers: Mapping[str, str]) -> float | None:
    for key, value in headers.items():
        if key.lower() == "retry-after":
            try:
                return min(max(float(value), 0.0), RETRY_AFTER_CAP_S)
            except ValueError:
                return None
    return None


_ERRORS_BY_STATUS = {
    400: (INVALID, EXPIRED, DENIED),
    409: (CONFLICT,),
    429: (SLOW_DOWN, RATE_LIMITED),
    503: (UNAVAILABLE,),
}


def classify(  # noqa: PLR0911 -- one return per O5 table row
    http_status: int, body: object, headers: Mapping[str, str] | None = None
) -> Outcome:
    """Map an HTTP result to an O5 outcome (``http_status`` 0 = transport failure)."""
    retry_after = _retry_after(headers or {})
    body = body if isinstance(body, dict) else {}
    interval = body.get("interval") if _bounded_int(body.get("interval"), MAX_INTERVAL_S) else None
    if http_status == 200:  # noqa: PLR2004 -- protocol status code
        if body.get("status") == PENDING:
            return Outcome(PENDING, interval=interval)
        if body.get("status") == ISSUED:
            return Outcome(ISSUED, issued={k: v for k, v in body.items() if k != "status"})
        return Outcome(PROTOCOL_ERROR, diagnostic="unexpected status in a 200 response")
    error = body.get("error")
    if error in _ERRORS_BY_STATUS.get(http_status, ()):
        return Outcome(error, interval=interval, retry_after=retry_after)
    if http_status == 429:  # noqa: PLR2004 -- unlabelled 429: still never sooner than Retry-After
        return Outcome(RATE_LIMITED, retry_after=retry_after)
    if http_status == 400:  # noqa: PLR2004 -- unlabelled 400 is the generic error
        return Outcome(INVALID)
    if http_status == 0:
        return Outcome(TRANSIENT)
    if not 100 <= http_status <= 599:  # noqa: PLR2004 -- HTTP status range
        return Outcome(PROTOCOL_ERROR, retry_after=retry_after, diagnostic="unexpected HTTP status")
    return Outcome(
        PROTOCOL_ERROR, retry_after=retry_after, diagnostic=f"unexpected HTTP {http_status}"
    )


# --------------------------------------------------------------------------
# Transitions
# --------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Step:
    """The next state and what the caller does next, after ``delay_s`` seconds.

    ``action`` is ``start``, ``poll``, ``install`` or ``stop``. No step ever
    replaces the key: replacement is an explicit owner-authorised command.
    """

    state: dict
    action: str
    delay_s: float = 0.0
    issued: dict | None = None
    diagnostic: str | None = None


def _backoff(failures: int, cap: float, rng: Callable[[], float]) -> float:
    """Exponential backoff with full jitter."""
    # Bound the exponent: an unbounded 2**n overflows float after ~1024 failures.
    exponent = min(max(failures - 1, 0), _BACKOFF_MAX_EXPONENT)
    return rng() * min(cap, BACKOFF_BASE_S * 2**exponent)


def _refresh(state: dict, delay: float, failures: int = 0) -> Step:
    """Restart with the same key and a new request_id; the server supersedes the old one."""
    keep = {key: state[key] for key in _KEY_FIELDS}
    for mark in ("wall_high_water", "mono_high_water"):
        if mark in state:
            keep[mark] = state[mark]
    if state.get("pairing_id"):
        keep["last_request"] = {key: state[key] for key in _REQUEST_FIELDS}
    elif "last_request" in state:
        keep["last_request"] = state["last_request"]
    fresh = {**keep, "state": KEYED, "request_id": secrets.token_hex(16), "failures": failures}
    return Step(fresh, "start", delay)


def monotonic_continuous(state: dict, now: Clock) -> bool:
    """Whether ``now.mono`` is comparable with the request's stored monotonic values.

    Only a matching boot identity, or the very same process, proves it.
    Value ordering never does: a rebooted host can already have more uptime
    than the old recorded high.
    """
    if now.process == state.get("process"):
        return True
    return now.boot_id is not None and now.boot_id == state.get("boot_id")


def deadline_passed(state: dict, now: Clock, extra_s: float = 0.0) -> bool:
    """Whether a pending request's local deadline (plus ``extra_s``) is reached.

    Without proven monotonic continuity (another boot, or no boot identity
    after a restart) the elapsed time is unknowable, so the deadline counts
    as passed rather than guessed. With it, the monotonic deadline is exact
    and a wall clock set back cannot extend it. The wall deadline, against
    the highest wall time ever recorded, is a second bound either way.
    """
    if not monotonic_continuous(state, now) or now.mono < state.get("mono_high_water", now.mono):
        return True
    return _wall_passed(state, now, extra_s) or now.mono >= state["deadline_mono"] + extra_s


def _wall_passed(state: dict, now: Clock, extra_s: float) -> bool:
    wall = max(now.wall, state.get("wall_high_water", now.wall))
    return wall >= state["deadline_wall"] + extra_s


def _raise_marks(state: dict, now: Clock) -> dict:
    """Record the highest clock readings seen; never lower them."""
    marks = {"wall_high_water": max(now.wall, state.get("wall_high_water", now.wall))}
    if monotonic_continuous(state, now):
        marks["mono_high_water"] = max(now.mono, state.get("mono_high_water", now.mono))
    return {**state, **marks}


def resume(state: dict, now: Clock, enrolled: bool) -> Step:  # noqa: PLR0911 -- one per state
    """Decide the next action; run at boot, after a pause, and before EVERY poll dispatch.

    No poll is dispatched at or after the deadline, whatever backoff or
    Retry-After came before. A persisted deadline is never reset or extended,
    and the deadline is judged on the stored marks before they are raised.
    """
    if enrolled or state["state"] == ENROLLED:
        return Step({**state, "state": ENROLLED}, "stop")
    if state["state"] in (STOPPED_DENIED, STOPPED_CONFLICT):
        return Step(state, "stop")
    if state["state"] == KEYED:
        return Step(state, "start")
    if state.get("recovering"):
        # The separate, bounded 24 h path for an already approved/issued
        # request. It may span a reboot, so it is bounded by the wall clock
        # (plus monotonic time when continuous); the server enforces 24 h.
        passed = _wall_passed(state, now, RECOVERY_WINDOW_S) or (
            monotonic_continuous(state, now)
            and now.mono >= state["deadline_mono"] + RECOVERY_WINDOW_S
        )
        if passed:
            stopped = {k: v for k, v in state.items() if k != "recovering"}
            return Step({**stopped, "state": STOPPED_CONFLICT}, "stop")
        return Step(_raise_marks(state, now), "poll")
    if deadline_passed(state, now):
        return _refresh(_raise_marks(state, now), 0.0)
    return Step(_raise_marks(state, now), "poll")


def after_start(  # noqa: PLR0913 -- the HTTP result plus clock and jitter source
    state: dict,
    http_status: int,
    body: object,
    headers: Mapping[str, str] | None,
    sent: Clock,
    rng: Callable[[], float] = random.random,
) -> Step:
    """Transition after a start attempt (``http_status`` 0 = transport failure).

    ``sent`` is the clock reading taken immediately before the request went out.
    """
    if http_status == 201:  # noqa: PLR2004 -- protocol status code
        waiting = parse_start_response(state, body, sent)
        return Step(waiting, "poll", float(waiting["interval"]))
    outcome = classify(http_status, body, headers)
    if outcome.kind == CONFLICT:
        # The key already has an approved or issued identity. Keep the key and
        # state, stop automatic starts; see ``recover_conflict``.
        return Step({**state, "state": STOPPED_CONFLICT}, "stop")
    return start_failed(state, outcome, rng)


def start_failed(state: dict, outcome: Outcome, rng: Callable[[], float] = random.random) -> Step:
    """Back off after a failed nonce fetch or start; then a fresh nonce and request_id.

    Every failure, including a generic 400 for a stale, reused or out-of-order
    nonce, waits at least ``BACKOFF_BASE_S``: never an immediate refetch loop.
    """
    failures = state.get("failures", 0) + 1
    cap = TRANSPORT_BACKOFF_CAP_S if outcome.kind in (TRANSIENT, UNAVAILABLE) else BACKOFF_CAP_S
    earliest = max(BACKOFF_BASE_S, outcome.retry_after or 0.0)
    delay = earliest + _backoff(failures, cap, rng)
    # A new request_id per retry with the same key: a lost 201 is superseded
    # by the server, never duplicated.
    step = _refresh(state, delay, failures)
    return dataclasses.replace(step, diagnostic=outcome.diagnostic)


_RETRYABLE = (RATE_LIMITED, UNAVAILABLE, TRANSIENT, PROTOCOL_ERROR)


def after_poll(  # noqa: PLR0911 -- one return per O5 outcome
    state: dict,
    outcome: Outcome,
    rng: Callable[[], float] = random.random,
) -> Step:
    """Transition after a poll of a ``WAITING`` state.

    Rate limits, slow_down and outages keep the SAME request: only expiry,
    an invalid request, denial or issuance end it. The caller runs
    ``resume`` before each poll dispatch for the local deadline. A response
    to a poll already in flight is handled here even past the deadline: only
    a fully validated ``issued`` response installs, and nothing extends it.
    """
    if outcome.kind not in _RETRYABLE:
        # A definitive server answer ends a conflict recovery; a retryable
        # failure keeps it, so an issued identity can still be fetched.
        state = {key: value for key, value in state.items() if key != "recovering"}
    if outcome.kind == ISSUED:
        validate_issued(outcome.issued or {})
        return Step({**state, "failures": 0}, "install", issued=outcome.issued)
    if outcome.kind == DENIED:
        return Step({**state, "state": STOPPED_DENIED}, "stop")
    if outcome.kind == EXPIRED:
        return _refresh(state, rng() * BACKOFF_BASE_S)
    if outcome.kind == INVALID:
        # Unknown pairing, wrong code or bad proof: start over, backing off.
        failures = state.get("failures", 0) + 1
        return _refresh(state, BACKOFF_BASE_S + _backoff(failures, BACKOFF_CAP_S, rng), failures)
    if outcome.kind == PENDING:
        interval = max(outcome.interval or 0, state["interval"])
        return Step({**state, "interval": interval, "failures": 0}, "poll", float(interval))
    if outcome.kind == SLOW_DOWN:
        raised = max(outcome.interval or 0, state["interval"] + SLOW_DOWN_INCREMENT_S)
        interval = min(raised, MAX_INTERVAL_S)
        delay = max(float(interval), outcome.retry_after or 0.0)
        return Step({**state, "interval": interval, "failures": 0}, "poll", delay)
    # rate_limited, temporarily_unavailable, a transport failure or a protocol
    # error: same key and request, expiry unchanged. ``resume`` before the
    # next poll hands an expired request to the normal expiry path.
    failures = state.get("failures", 0) + 1
    cap = BACKOFF_CAP_S if outcome.kind == RATE_LIMITED else TRANSPORT_BACKOFF_CAP_S
    # Never sooner than Retry-After; jitter on top so robots sharing one
    # ceiling do not all retry at the instant the window reopens.
    earliest = max(float(state["interval"]), outcome.retry_after or 0.0)
    delay = earliest + _backoff(failures, cap, rng)
    return Step({**state, "failures": failures}, "poll", delay, diagnostic=outcome.diagnostic)


def deny_cleared(state: dict) -> Step:
    """Explicit local retry after a denial: same key, fresh request."""
    if state["state"] != STOPPED_DENIED:
        raise ValueError("not a denied pairing")
    return _refresh(state, 0.0)


def recover_conflict(state: dict) -> Step:
    """Explicit local recovery after a conflict: resume the known request, never rekey.

    With a known earlier request, poll it once more: an issued identity is
    replayed and installed. Without one, stay stopped: only the explicit,
    owner-authorised replacement workflow can continue.
    """
    if state["state"] != STOPPED_CONFLICT:
        raise ValueError("not a conflicted pairing")
    known = state.get("last_request")
    if known is None:
        return Step(state, "stop")
    resumed = {**state, **known, "state": WAITING, "recovering": True, "failures": 0}
    del resumed["last_request"]
    return Step(resumed, "poll")
