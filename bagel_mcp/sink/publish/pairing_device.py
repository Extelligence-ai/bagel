"""Device-code pairing (method A): wire format, persisted state and transitions.

Dormant: nothing imports this module yet. It holds the robot side of the
device-code flow as pure functions (envelopes, proofs, response validation,
state transitions) plus durable state-file I/O. The worker, settings flag,
CLI and display surfaces come later and drive these functions.

Contract-pinned values ("wire pins v1") live together under "Contract
constants" so a contract change is a one-line edit there.

Pending deadline (``deadline_passed``). Each request records the clock
source it started with (``clock_source``: ``CLOCK_SOURCE_BOOTTIME`` or
``CLOCK_SOURCE_MONOTONIC``). Without monotonic continuity (another boot, no
boot identity after a restart, or another clock source) the request counts
as expired. With continuity:
- ``CLOCK_SOURCE_BOOTTIME`` (Linux CLOCK_BOOTTIME, which keeps counting
  through suspend): the monotonic deadline ``deadline_mono`` alone decides,
  so a wall-clock step in either direction can neither extend nor shorten it.
- ``CLOCK_SOURCE_MONOTONIC`` (the fallback, which may pause during suspend):
  BOTH bounds apply, ``deadline_mono`` and ``deadline_wall`` against the wall
  high-water mark, so a paused monotonic clock can never extend the request.
The wall high-water mark (``wall_high_water``) never falls. For a
``CLOCK_SOURCE_BOOTTIME`` request under continuity it is capped at
``anchor_wall + (mono_now - anchor_mono) + WALL_SLACK_S`` (5 s), where the
anchor is fixed when the request starts, so the slack never accumulates
across observations. On the ``CLOCK_SOURCE_MONOTONIC`` fallback it is the
unclamped maximum of observed wall times, so a suspend that pauses the
monotonic clock still reaches the wall deadline.

Show command (``python -m bagel_mcp.sink.publish.pairing_device --show
[--json]``): read-only, it reads only the public status file. Exit codes:
0 code shown (pending, not stale), 1 error (including an invalid status
file), 2 enrolled, 3 no status file or disabled, 4 stale, 5 denied,
6 conflict, 7 working with no code to show yet (keyed, backoff or
installing, not stale). Enrolled, disabled, denied and conflict keep their
own codes even when stale; stale (4) applies only to pending, keyed,
backoff and installing. A pending status whose ``expires_at`` has passed
shows no code and exits 7. ``--json`` always prints all eight
``SHOW_KEYS`` with null for absent values; the ``none`` shape (no or invalid
status file) is state ``"none"`` with ``stale`` false. Usage errors and
``--help`` exit 1, never a status code.

Secrets: ``device_code`` and the private key are stored only in
``STATE_FILE`` (0600). ``status_fields`` is the only view meant for display
and carries neither. Error messages are fixed strings: they never echo
request or response bodies.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime
import hashlib
import json
import math
import os
import pathlib
import random
import re
import secrets
import stat
from collections.abc import Callable, Iterator, Mapping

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

# Discovery serialization budget: escaped-content bytes per string
# (``escaped_size``: json.dumps(value, ensure_ascii=True) minus the quotes).
DISCOVERY_ESCAPED_BUDGETS = {
    "hostname": 200,
    "platform": 200,
    "architecture": 100,
    "bagel_version": 100,
    "build_id": 200,
    "vcs_ref": 100,
    "hardware_manufacturer": 200,
    "hardware_serial": 200,
}
NULLABLE_DISCOVERY = ("hardware_manufacturer", "hardware_serial")
CONTROLLER_ID_RE = re.compile(r"ctl_[a-f0-9]{32}")
CSR_MAX_CHARS = 4096
CSR_MAX_ESCAPED = 4608
PROOF_MAX_LENGTH = 512
START_BODY_MAX_AT_MAXIMA = 7264  # the complete compact start body at every maximum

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
REQUEST_TOO_LARGE = "request_too_large"  # 413: never resend the same payload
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
NEW_REQUEST_FILE = ".pairing-device-new"  # ``--new`` asks a running worker to clear

BACKOFF_BASE_S = 10.0
BACKOFF_CAP_S = 300.0
TRANSPORT_BACKOFF_CAP_S = 60.0
# Ceiling on a server's Retry-After. Within a pending request the delay is
# also clamped to the remaining lifetime; ``resume`` then refreshes it.
RETRY_AFTER_CAP_S = 600.0
# The bounded recovery path for an approved/issued request (not a grace
# period for pending requests, which have none).
RECOVERY_WINDOW_S = 86_400.0
# How far the wall mark may run ahead of monotonic elapsed time (clock jitter).
WALL_SLACK_S = 5.0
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
    "clock_source",
    "anchor_wall",
    "anchor_mono",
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
    # Which monotonic clock ``mono`` came from; the fallback is assumed by
    # default because it keeps both deadline bounds.
    source: str = "monotonic"


CLOCK_SOURCE_BOOTTIME = "boottime"
CLOCK_SOURCE_MONOTONIC = "monotonic"
CLOCK_SOURCES = (CLOCK_SOURCE_BOOTTIME, CLOCK_SOURCE_MONOTONIC)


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


def monotonic_reading(clock: object | None = None) -> tuple[float, str]:
    """Read CLOCK_BOOTTIME where available (it counts through suspend), else monotonic.

    Returns ``(seconds, source)``. ``clock`` is the ``time`` module,
    injectable for tests.
    """
    import time

    clock = time if clock is None else clock
    boottime = getattr(clock, "CLOCK_BOOTTIME", None)
    if boottime is not None:
        try:
            return clock.clock_gettime(boottime), CLOCK_SOURCE_BOOTTIME  # type: ignore[attr-defined]
        except OSError:
            pass
    return clock.monotonic(), CLOCK_SOURCE_MONOTONIC  # type: ignore[attr-defined]


def read_clock() -> Clock:
    """Read the clocks for a pending-deadline decision."""
    import time

    mono, source = monotonic_reading()
    return Clock(time.time(), mono, read_boot_id(), _PROCESS, source)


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
    "diagnostic",
)
_OPTIONAL_STATUS_KEYS = ("diagnostic",)
_REQUIRED_STATUS_KEYS = set(STATUS_KEYS) - set(_OPTIONAL_STATUS_KEYS)
STALE_AFTER_S = 180
DIAGNOSTIC_MAX_LENGTH = 200
STATUS_MAX_BYTES = 64 * 1024  # a larger status file is invalid


class StartBudgetError(ValueError):
    """The start request cannot fit its agreed byte budget (a non-retryable stop)."""


class UnsafeIdentityDirectoryError(ValueError):
    """The identity directory is writable by group or other; pairing refuses to lock it."""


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
    version = values["protocol_version"]
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise ValueError("protocol_version must be the integer 1")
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
    moment = datetime.datetime.fromtimestamp(int(epoch_s), tz=datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


_KEY_FIELDS = ("enroll_url", "private_key_pem", "csr_pem", "discovery", "public_key_sha256")


def escaped_size(value: str) -> int:
    """Escaped-content bytes: ``json.dumps(value, ensure_ascii=True)`` without its quotes."""
    return len(json.dumps(value, ensure_ascii=True)) - 2


_SURROGATES = range(0xD800, 0xE000)
REPLACEMENT_CHARACTER = "\ufffd"


def _replace_surrogates(value: str) -> str:
    """Replace each surrogate code point (U+D800-U+DFFF) with U+FFFD.

    Local sanitization of descriptive discovery text only, before fitting and
    signing; valid characters, astral ones included, are unchanged.
    """
    return "".join(REPLACEMENT_CHARACTER if ord(char) in _SURROGATES else char for char in value)


def _escaped_prefix(value: str, budget: int) -> str:
    """Return the longest code-point prefix of ``value`` whose escaped size fits ``budget``."""
    used = 0
    for index, char in enumerate(value):
        used += escaped_size(char)
        if used > budget:
            return value[:index]
    return value


def fit_discovery(discovery: Mapping) -> dict:
    """Bound discovery to the agreed serialization budget, before signing.

    Each descriptive string becomes its longest code-point prefix within its
    escaped-content budget (``DISCOVERY_ESCAPED_BUDGETS``), after each
    surrogate code point in it is replaced with U+FFFD. Hardware fields may
    stay null. ``controller_id`` must match its exact pattern and is never
    replaced or truncated. Unexpected types are refused.
    """
    if set(discovery) != {*DISCOVERY_ESCAPED_BUDGETS, "controller_id", "container"}:
        raise ValueError("discovery fields do not match the contract")
    controller_id = discovery["controller_id"]
    if not isinstance(controller_id, str) or not CONTROLLER_ID_RE.fullmatch(controller_id):
        raise ValueError("invalid controller_id")
    if type(discovery["container"]) is not bool:
        raise ValueError("container must be a boolean")
    fitted = {"controller_id": controller_id, "container": discovery["container"]}
    for key, budget in DISCOVERY_ESCAPED_BUDGETS.items():
        value = discovery[key]
        if value is None and key in NULLABLE_DISCOVERY:
            fitted[key] = None
            continue
        if not isinstance(value, str):
            raise ValueError(f"invalid discovery field {key}")
        fitted[key] = _escaped_prefix(_replace_surrogates(value), budget)
    return fitted


def check_csr(csr_pem: str) -> None:
    """Refuse (never truncate) a CSR over 4096 characters or 4608 escaped bytes."""
    if len(csr_pem) > CSR_MAX_CHARS or escaped_size(csr_pem) > CSR_MAX_ESCAPED:
        raise StartBudgetError("CSR exceeds the start budget")


def new_attempt(directory: pathlib.Path, enroll_url: str, previous: dict | None = None) -> dict:
    """Return a ``KEYED`` state with a fresh request_id.

    Keeps the key, CSR and discovery of ``previous`` so a refreshed code shows
    the same fingerprint; generates them otherwise. Nothing is sent.
    """
    from bagel_mcp.sink.publish import identity, pairing

    _refuse_url_extras(enroll_url)  # before normalization, which drops a fragment
    enroll_url = normalize_enroll_url(enroll_url)
    identity._validate_enroll_url(enroll_url)
    if previous is not None:
        if previous.get("state") == STOPPED_CONFLICT:
            # Never drop the only pointer to an approved identity.
            raise ValueError("conflicted pairing: use recover_conflict or explicit replacement")
        if previous.get("state") == STOPPED_DENIED:
            raise ValueError("denied pairing: use deny_cleared, an explicit local retry")
        same_service = normalize_enroll_url(previous.get("enroll_url", "")) == enroll_url
        if same_service:
            # Same key; keeps last_request and the clock marks for recovery.
            # Refit too: a state written before the budget was pinned is
            # brought within it before anything is signed again.
            refitted = {**previous, "enroll_url": enroll_url}
            refitted["discovery"] = fit_discovery(previous["discovery"])
            return _refresh(refitted, 0.0).state
        if previous.get("pairing_id") or previous.get("last_request"):
            raise ValueError("pairing in progress for another service: replace it explicitly")
    from cryptography.hazmat.primitives import serialization

    key_pem, csr_pem = identity.generate_key_and_csr()
    check_csr(csr_pem.decode())
    key = serialization.load_pem_private_key(key_pem, password=None)
    keep = {
        "enroll_url": enroll_url,
        "private_key_pem": key_pem.decode(),
        "csr_pem": csr_pem.decode(),
        "discovery": fit_discovery(pairing.discover(directory)),
        "public_key_sha256": public_key_sha256(key.public_key()),
    }
    return {**keep, "state": KEYED, "request_id": secrets.token_hex(16), "failures": 0}


@contextlib.contextmanager
def transaction(directory: pathlib.Path, held: object | None = None) -> Iterator[list]:
    """Load, let the caller transition, and save, all under the device-pairing lock.

    Contract:
    - Yields a one-item list ("the box") holding the loaded state, or None if
      there is no state file. The caller replaces ``box[0]`` with the new state.
    - On a normal exit, a non-None ``box[0]`` is saved durably before the lock
      is released. If the caller raises, nothing is saved.
    - The lock is non-blocking: ``filelock.Timeout`` is raised at once if
      another holder has it, so two writers never act on the same state.
    - Pass ``held`` (from ``hold``) to reuse a lock this process already holds
      for its lifetime; the lock is then neither taken nor released here. It
      must be the lock for this same directory, or ValueError is raised.
    - The yielded state holds the private key and the device_code: never log it.
    """
    if held is not None:
        expected = os.path.abspath(directory / LOCK_FILE)
        if os.path.abspath(str(getattr(held, "lock_file", ""))) != expected:
            raise ValueError("held lock is not this identity directory's pairing lock")
    lock = held if held is not None else acquire_lock(directory)
    try:
        box = [load_state(directory)]
        yield box
        if box[0] is not None:
            save_state(directory, box[0])
    finally:
        if held is None:
            lock.release()


@contextlib.contextmanager
def hold(directory: pathlib.Path) -> Iterator[object]:
    """Hold the device-pairing lock for a long-lived owner (the worker).

    Held across every request, including the start POST, so no other local
    process can start, poll or supersede in between. Raises
    ``filelock.Timeout`` at once if another holder has it.
    """
    lock = acquire_lock(directory)
    try:
        yield lock
    finally:
        lock.release()


def check_identity_directory(directory: pathlib.Path) -> tuple[int, int] | None:
    """Refuse an identity directory another user could control.

    The parent is resolved first (a symlinked parent such as ``~/.bagel`` is
    judged by its target, since a symlink's own mode is meaningless), then
    refused if it is owned by anyone but this process's euid or root, or is
    world-writable (with or without the sticky bit). An existing directory is examined
    with ``lstat`` first, so a symlink owned by another user is never
    followed, and the directory itself must be owned by this euid. Returns
    the directory's (st_dev, st_ino) so the caller can confirm, once locked,
    that it is still the same directory. Raises ``UnsafeIdentityDirectoryError``.
    """
    directory = pathlib.Path(os.path.abspath(directory))
    euid = os.geteuid()
    parent_path = os.path.realpath(directory.parent)
    try:
        parent = os.stat(parent_path)
    except FileNotFoundError:
        parent = None  # created with the directory, by this process
    if parent is not None:
        mode = stat.S_IMODE(parent.st_mode)
        if parent.st_uid not in (euid, 0):
            raise UnsafeIdentityDirectoryError(
                f"The parent of identity directory {directory} is owned by uid "
                f"{parent.st_uid}; it must belong to this process (uid {euid}) or root."
            )
        if mode & 0o002:  # world-writable, sticky or not: refused outright
            raise UnsafeIdentityDirectoryError(
                f"The parent of identity directory {directory} is world-writable; "
                "move the identity directory somewhere only its owner can write."
            )
    try:
        link = os.lstat(directory)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(link.st_mode) and link.st_uid != euid:
        raise UnsafeIdentityDirectoryError(
            f"Identity directory {directory} is a symlink owned by another user."
        )
    target = os.stat(directory)
    if not stat.S_ISDIR(target.st_mode):
        raise UnsafeIdentityDirectoryError(f"Identity directory {directory} is not a directory.")
    if target.st_uid != euid:
        raise UnsafeIdentityDirectoryError(
            f"Identity directory {directory} is owned by uid {target.st_uid}, "
            f"not this process (uid {euid})."
        )
    return target.st_dev, target.st_ino


def acquire_lock(directory: pathlib.Path) -> object:
    """Take the per-identity-directory device-pairing lock without waiting.

    A directory created here is made 0700. An existing one is never chmodded:
    it holds the certificate, key and identity.yaml and may be a mount owned
    by another uid. Whether this call created it or found it, the full
    ownership and mode check runs again on the directory that now exists,
    BEFORE the first write into it (the lock file): another user could have
    created it between the first check and ``mkdir``. Once locked, its device
    and inode must still match what was checked. The lock file is created
    0600. Raises ``UnsafeIdentityDirectoryError``, or ``filelock.Timeout``
    when another holder has the lock; the caller releases the returned lock.
    """
    from filelock import FileLock

    check_identity_directory(directory)  # the parent, before creating anything
    try:
        directory.mkdir(parents=True, mode=0o700)
    except FileExistsError:
        pass
    else:
        directory.chmod(0o700)  # we created it: undo any umask widening
    checked = check_identity_directory(directory)  # the directory that now exists
    if checked is None or stat.S_IMODE(os.stat(directory).st_mode) & 0o022:
        raise UnsafeIdentityDirectoryError(
            f"Identity directory {directory} is writable by group or other; "
            "make it writable only by its owner before pairing."
        )
    lock = FileLock(str(directory / LOCK_FILE), mode=0o600, thread_local=False)
    lock.acquire(timeout=0)
    current = os.stat(directory)
    if (current.st_dev, current.st_ino) != checked:
        lock.release()
        raise UnsafeIdentityDirectoryError(f"Identity directory {directory} changed while locking.")
    return lock


def _refuse_url_extras(url: str) -> None:
    """Refuse userinfo, a query or a fragment rather than silently dropping them."""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if "@" in parts.netloc or parts.query or parts.fragment:
        raise ValueError("enroll URL must not carry userinfo, a query or a fragment")


def normalize_enroll_url(url: str) -> str:
    """Normalise scheme/host case and trailing slashes so cosmetic changes never rekey."""
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))


def save_state(directory: pathlib.Path, state: dict) -> None:
    """Durably write the secret state file (0600)."""
    from bagel_mcp.sink.publish import pairing

    pairing._durable_write(directory / STATE_FILE, json.dumps(state).encode(), mode=0o600)


def _reject_constant(name: str) -> None:
    raise ValueError(name)


def load_state(directory: pathlib.Path) -> dict | None:
    """Load the state file; ``None`` if absent. Raises ValueError if malformed.

    Every field the transitions use is type-checked here, so a damaged file
    fails at load with one fixed message rather than as a TypeError later.
    """
    path = directory / STATE_FILE
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(), parse_constant=_reject_constant)
    except (OSError, ValueError) as exc:
        raise ValueError("unreadable device pairing state") from exc
    if not _valid_state(state):
        raise ValueError("unreadable device pairing state")
    return state


def _valid_state(state: object) -> bool:  # noqa: PLR0911 -- one check per field group
    if not isinstance(state, dict) or state.get("state") not in STATES:
        return False
    text = ("enroll_url", "request_id", "private_key_pem", "csr_pem", "public_key_sha256")
    if not all(isinstance(state.get(key), str) for key in text):
        return False
    if not REQUEST_ID_RE.fullmatch(state["request_id"]) or not FINGERPRINT_RE.fullmatch(
        state["public_key_sha256"]
    ):
        return False
    if not _valid_discovery(state.get("discovery")):
        return False
    if type(state.get("failures")) is not int or state["failures"] < 0:
        return False
    if "recovering" in state and state["recovering"] is not True:
        return False
    if not _valid_stop_fields(state):
        return False
    if any(
        key in state and not _is_number(state[key])
        for key in ("wall_high_water", "mono_high_water")
    ):
        return False
    if state["state"] == WAITING and not _valid_pending(state):
        return False
    return "last_request" not in state or _valid_pending(state["last_request"])


def _valid_stop_fields(state: dict) -> bool:
    rejected = state.get("rejected_413")
    if rejected is not None and not (
        isinstance(rejected, dict)
        and set(rejected) == {"operation", "payload_sha256"}
        and rejected["operation"] in REJECTED_OPERATIONS
        and isinstance(rejected["payload_sha256"], str)
        and FINGERPRINT_RE.fullmatch(rejected["payload_sha256"])
    ):
        return False
    return "stop_reason" not in state or isinstance(state["stop_reason"], str)


def _valid_discovery(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and (item is None or type(item) in (str, bool))
        for key, item in value.items()
    )


def _valid_pending(state: dict) -> bool:
    return (
        isinstance(state.get("pairing_id"), str)
        and PAIRING_ID_RE.fullmatch(state["pairing_id"]) is not None
        and isinstance(state.get("device_code"), str)
        and DEVICE_CODE_RE.fullmatch(state["device_code"]) is not None
        and valid_user_code(state.get("user_code"))
        and _bounded_int(state.get("interval"), MAX_INTERVAL_S)
        and all(_is_number(state.get(key)) for key in ("deadline_wall", "deadline_mono"))
        and (state.get("boot_id") is None or isinstance(state["boot_id"], str))
        and isinstance(state.get("process"), str)
        and state.get("clock_source") in CLOCK_SOURCES
        and all(_is_number(state.get(key)) for key in ("anchor_wall", "anchor_mono"))
    )


def _is_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def status_fields(
    state: dict,
    now: float,
    display_state: str | None = None,
    pid: int | None = None,
    diagnostic: str | None = None,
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
        # A fixed diagnostic (never a body or secret); the stop reason if any.
        "diagnostic": diagnostic or state.get("stop_reason"),
    }


def write_status(  # noqa: PLR0913 -- the status fields plus who writes them
    directory: pathlib.Path,
    state: dict,
    now: float,
    display_state: str | None = None,
    pid: int | None = None,
    diagnostic: str | None = None,
) -> None:
    """Write the public status file read by display surfaces."""
    from bagel_mcp.sink.publish import identity

    fields = status_fields(state, now, display_state, pid, diagnostic)
    identity._atomic_write(directory / STATUS_FILE, json.dumps(fields).encode(), mode=0o600)


def _parse_rfc3339(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        return None
    try:
        parsed = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return parsed.replace(tzinfo=datetime.timezone.utc)


def read_status(directory: pathlib.Path) -> dict | None:
    """Read the status file as untrusted input; ``None`` if absent or invalid."""
    try:
        with (directory / STATUS_FILE).open("rb") as handle:
            raw = handle.read(STATUS_MAX_BYTES + 1)
        if len(raw) > STATUS_MAX_BYTES:
            return None
        status = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    # Accept files written before newer optional keys existed (currently
    # ``diagnostic``): every required key must be present, nothing unknown.
    if not isinstance(status, dict) or not (
        _REQUIRED_STATUS_KEYS <= set(status) <= set(STATUS_KEYS)
    ):
        return None
    status = {key: None for key in _OPTIONAL_STATUS_KEYS} | status
    fingerprint = status["public_key_sha256"]
    pending = status["state"] == WAITING
    if not (
        status["state"] in DISPLAY_STATES
        and isinstance(fingerprint, str)
        and FINGERPRINT_RE.fullmatch(fingerprint) is not None
        and status["fingerprint_display"] == format_fingerprint(fingerprint)
        and _parse_rfc3339(status["updated_at"]) is not None
        and _valid_diagnostic(status["diagnostic"])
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


def _valid_diagnostic(value: object) -> bool:
    return value is None or (
        isinstance(value, str) and len(value) <= DIAGNOSTIC_MAX_LENGTH and value.isprintable()
    )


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
    http_status: int,
    body: object,
    headers: Mapping[str, str] | None = None,
    now_wall: float | None = None,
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
    outcome = classify(http_status, body, headers, now_wall)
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
    # Signed exactly as fitted: never truncate or normalize after signing.
    check_csr(state["csr_pem"])
    if fit_discovery(state["discovery"]) != state["discovery"]:
        raise StartBudgetError("discovery exceeds the start budget")
    body = {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": state["request_id"],
        "nonce": nonce,
        "csr_pem": state["csr_pem"],
        "discovery": state["discovery"],
    }
    body["proof"] = sign(state["private_key_pem"], start_envelope(body))
    if len(body["proof"]) > PROOF_MAX_LENGTH:
        raise StartBudgetError("proof exceeds the start budget")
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
    """HTTPS only, printable, bounded, with a plain ASCII host and no userinfo."""
    from urllib.parse import urlsplit

    if not isinstance(value, str) or len(value) > MAX_URI_LENGTH or not value.isprintable():
        return False
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and value.startswith("https://")
        and host is not None
        and host.isascii()
        and "@" not in parts.netloc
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
        "clock_source": sent.source,
        # Fixed for this request's lifetime: the wall-slack cap is measured
        # from here, so it never accumulates.
        "anchor_wall": sent.wall,
        "anchor_mono": sent.mono,
        "failures": 0,
    }


def valid_credential_generation(value: object) -> bool:
    """Strict integer in [1, 2**31 - 1]; never a bool, float, string or null."""
    return type(value) is int and 1 <= value <= CREDENTIAL_GENERATION_MAX


def validate_issued(issued: Mapping) -> None:
    """Check the O7 field set; ``pairing.install`` does the certificate checks."""
    if any(issued.get(key) is None for key in ISSUED_REQUIRED_FIELDS):
        raise PairingProtocolError("Issued pairing response is incomplete.")
    text_fields = [key for key in ISSUED_REQUIRED_FIELDS if key != "credential_generation"]
    if any(not isinstance(issued[key], str) or not issued[key] for key in text_fields):
        raise PairingProtocolError("Issued pairing response has a field of the wrong type.")
    renew_url = issued.get("renew_url")
    if renew_url is not None and not isinstance(renew_url, str):
        raise PairingProtocolError("Issued pairing response has a field of the wrong type.")
    if not valid_credential_generation(issued["credential_generation"]):
        raise PairingProtocolError("Issued pairing response has an invalid credential generation.")


@dataclasses.dataclass(frozen=True)
class Outcome:
    """A classified start or poll HTTP result."""

    kind: str  # an O5 discriminator, TRANSIENT or PROTOCOL_ERROR
    interval: int | None = None
    retry_after: float | None = None
    issued: dict | None = dataclasses.field(default=None, repr=False)
    # Sanitised, fixed text for PROTOCOL_ERROR; never a body or server-chosen value.
    diagnostic: str | None = None


def _retry_after(headers: Mapping[str, str], now_wall: float | None = None) -> float | None:
    """Parse delta-seconds or an HTTP-date, clamped to [0, ``RETRY_AFTER_CAP_S``].

    An HTTP-date needs ``now_wall``; without it, or for any other form
    (``nan``, ``inf``, ``1_0``, ``-5``), the header is ignored and our own
    backoff applies.
    """
    import email.utils

    for key, value in headers.items():
        if key.lower() != "retry-after":
            continue
        text = value.strip()
        if re.fullmatch(r"[0-9]{1,10}", text):  # ASCII digits, bounded: no overflow
            seconds = float(int(text))
        elif now_wall is None:
            return None
        else:
            try:
                when = email.utils.parsedate_to_datetime(text)
            except (TypeError, ValueError, IndexError):
                return None
            if when is None or when.tzinfo is None:
                return None
            seconds = when.timestamp() - now_wall
        return min(max(seconds, 0.0), RETRY_AFTER_CAP_S)
    return None


_ERRORS_BY_STATUS = {
    400: (INVALID, EXPIRED, DENIED),
    409: (CONFLICT,),
    429: (SLOW_DOWN, RATE_LIMITED),
    503: (UNAVAILABLE,),
}


# Status codes whose outcome does not depend on the body.
_FIXED_OUTCOMES = {
    0: Outcome(TRANSIENT),  # no HTTP response at all
    413: Outcome(REQUEST_TOO_LARGE, diagnostic="request too large"),
}


def classify(  # noqa: PLR0911 -- one return per O5 table row
    http_status: int,
    body: object,
    headers: Mapping[str, str] | None = None,
    now_wall: float | None = None,
) -> Outcome:
    """Map an HTTP result to an O5 outcome (``http_status`` 0 = transport failure)."""
    retry_after = _retry_after(headers or {}, now_wall)
    body = body if isinstance(body, dict) else {}
    interval = body.get("interval") if _bounded_int(body.get("interval"), MAX_INTERVAL_S) else None
    if http_status == 200:  # noqa: PLR2004 -- protocol status code
        if body.get("status") == PENDING:
            if interval is None:  # required, and a strict bounded integer
                return Outcome(PROTOCOL_ERROR, diagnostic="invalid pending interval")
            return Outcome(PENDING, interval=interval)
        if body.get("status") == ISSUED:
            return Outcome(ISSUED, issued={k: v for k, v in body.items() if k != "status"})
        return Outcome(PROTOCOL_ERROR, diagnostic="unexpected status in a 200 response")
    error = body.get("error")
    if error == SLOW_DOWN and "interval" in body and interval is None:
        return Outcome(PROTOCOL_ERROR, retry_after=retry_after, diagnostic="invalid interval")
    if error in _ERRORS_BY_STATUS.get(http_status, ()):
        return Outcome(error, interval=interval, retry_after=retry_after)
    if http_status == 429:  # noqa: PLR2004 -- unlabelled 429: still never sooner than Retry-After
        return Outcome(RATE_LIMITED, retry_after=retry_after)
    fixed = _FIXED_OUTCOMES.get(http_status)
    if fixed is not None:
        return fixed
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

    state: dict = dataclasses.field(repr=False)
    action: str = "stop"
    delay_s: float = 0.0
    issued: dict | None = dataclasses.field(default=None, repr=False)
    diagnostic: str | None = None

    def __repr__(self) -> str:
        """Show public fields only: the state holds the key and device_code."""
        public = {key: self.state.get(key) for key in ("state", "request_id", "public_key_sha256")}
        return (
            f"Step(action={self.action!r}, delay_s={self.delay_s!r}, "
            f"diagnostic={self.diagnostic!r}, state={public!r})"
        )

    __str__ = __repr__


def redacted(state: dict) -> dict:
    """Return a loggable copy of a state: no key, device_code or other secret."""
    secret = {"private_key_pem", "device_code", "last_request", "nonce"}
    return {key: value for key, value in state.items() if key not in secret}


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
    if now.source != state.get("clock_source"):
        return False  # values from different clocks are never comparable
    if now.process == state.get("process"):
        return True
    return now.boot_id is not None and now.boot_id == state.get("boot_id")


def deadline_passed(state: dict, now: Clock, extra_s: float = 0.0) -> bool:
    """Whether a pending request's local deadline (plus ``extra_s``) is reached.

    Without proven monotonic continuity the elapsed time is unknowable, so the
    deadline counts as passed rather than guessed. With it, under
    ``CLOCK_SOURCE_BOOTTIME`` the monotonic deadline alone decides (a wall
    step can neither extend nor shorten it). Under the
    ``CLOCK_SOURCE_MONOTONIC`` fallback, which may pause during suspend, the
    wall deadline against the high-water mark applies as well, so a local
    clock choice never extends the request.
    """
    if not monotonic_continuous(state, now) or now.mono < state.get("mono_high_water", now.mono):
        return True
    if now.mono >= state["deadline_mono"] + extra_s:
        return True
    return state["clock_source"] != CLOCK_SOURCE_BOOTTIME and _wall_passed(state, now, extra_s)


def _wall_passed(state: dict, now: Clock, extra_s: float) -> bool:
    wall = max(now.wall, state.get("wall_high_water", now.wall))
    return wall >= state["deadline_wall"] + extra_s


def _raise_marks(state: dict, now: Clock) -> dict:
    """Record the highest clock readings seen; never lower them.

    Only for a request started on ``CLOCK_SOURCE_BOOTTIME``, and under
    continuity, the wall mark is capped at
    ``anchor_wall + (now.mono - anchor_mono) + WALL_SLACK_S`` with the anchor
    fixed at the request's start: a forward wall-clock step cannot inflate
    it, and the slack is counted once, never per observation. On the
    ``CLOCK_SOURCE_MONOTONIC`` fallback the mark stays the plain maximum of
    observed wall times: a monotonic clock paused by suspend must not freeze
    it and hide the suspend from the wall deadline.
    """
    old_wall = state.get("wall_high_water", now.wall)
    wall = max(now.wall, old_wall)
    marks = {}
    if monotonic_continuous(state, now):
        if state["clock_source"] == CLOCK_SOURCE_BOOTTIME:
            elapsed = max(now.mono - state["anchor_mono"], 0.0)
            cap = state["anchor_wall"] + elapsed + WALL_SLACK_S
            wall = max(old_wall, min(now.wall, cap))
        marks["mono_high_water"] = max(now.mono, state.get("mono_high_water", now.mono))
    return {**state, **marks, "wall_high_water": wall}


def _stop_in_conflict(state: dict) -> dict:
    """Stop in ``conflict``, moving the request fields into ``last_request``."""
    known = {key: state[key] for key in _REQUEST_FIELDS}
    rest = {k: v for k, v in state.items() if k not in ("recovering", *_REQUEST_FIELDS)}
    return {**rest, "state": STOPPED_CONFLICT, "last_request": known}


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
            # Like every other stop: keep the request as recovery evidence.
            return Step(_stop_in_conflict(state), "stop")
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
        try:
            waiting = parse_start_response(state, body, sent)
        except PairingProtocolError:
            malformed = Outcome(PROTOCOL_ERROR, diagnostic="malformed start response")
            return start_failed(state, malformed, rng)
        return Step(waiting, "poll", float(waiting["interval"]))
    outcome = classify(http_status, body, headers, now_wall=sent.wall)
    if outcome.kind == CONFLICT:
        # The key already has an approved or issued identity. Keep the key and
        # state and stop automatic starts. With a known earlier request, make
        # exactly one automatic recovery attempt: poll that request (same key,
        # same device_code). A terminal answer there stops for local recovery.
        conflicted = {**state, "state": STOPPED_CONFLICT}
        if conflicted.get("last_request"):
            return recover_conflict(conflicted)
        return Step(conflicted, "stop")
    if outcome.kind == REQUEST_TOO_LARGE:
        # Non-retryable for this request: persist the rejection so the same
        # stable payload is never resent, even after a restart. No rekey.
        return Step(record_413(state, "start"), "stop", diagnostic=outcome.diagnostic)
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


def after_poll(  # noqa: C901, PLR0911 -- one branch per O5 outcome
    state: dict,
    outcome: Outcome,
    rng: Callable[[], float] = random.random,
    now: Clock | None = None,
) -> Step:
    """Transition after a poll of a ``WAITING`` state.

    Rate limits, slow_down and outages keep the SAME request: only expiry,
    an invalid request, denial or issuance end it. The caller runs
    ``resume`` before each poll dispatch for the local deadline. A response
    to a poll already in flight is handled here even past the deadline: only
    a fully validated ``issued`` response installs, and nothing extends it.
    """
    if outcome.kind == ISSUED:
        try:
            validate_issued(outcome.issued or {})
        except PairingProtocolError:
            # Never install a partial response: retry the same request.
            outcome = Outcome(PROTOCOL_ERROR, diagnostic="incomplete issued response")
        else:
            installed = {key: value for key, value in state.items() if key != "recovering"}
            return Step({**installed, "failures": 0}, "install", issued=outcome.issued)
    if outcome.kind == REQUEST_TOO_LARGE:
        # A poll body is bounded below the limit; a 413 means the request
        # cannot get through. Persist the rejection rather than resend it.
        return Step(record_413(state, "poll"), "stop", diagnostic=outcome.diagnostic)
    if outcome.kind == CONFLICT:
        # O5 has no 409 for poll: a retryable protocol error on the same
        # request, deadline untouched. Only a documented 409 on START leads to
        # the one automatic recovery poll.
        outcome = Outcome(PROTOCOL_ERROR, diagnostic="unexpected HTTP 409")
    if state.get("recovering") and outcome.kind in (DENIED, EXPIRED, INVALID):
        # Recovery found no deliverable identity: stop, keep the evidence, and
        # wait for explicit local recovery. Never start a replacement here.
        return Step(_stop_in_conflict(state), "stop")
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
    retry_after = outcome.retry_after or 0.0
    if now is not None and not state.get("recovering") and monotonic_continuous(state, now):
        # Never wait past the pending lifetime; ``resume`` refreshes it then.
        retry_after = min(retry_after, max(state["deadline_mono"] - now.mono, 0.0))
    earliest = max(float(state["interval"]), retry_after)
    delay = earliest + _backoff(failures, cap, rng)
    return Step({**state, "failures": failures}, "poll", delay, diagnostic=outcome.diagnostic)


REJECTED_OPERATIONS = ("start", "poll")


def rejection_digest(operation: str, state: dict) -> str:
    """SHA-256 over the parts of a request that do not change between retries.

    start: csr_pem and discovery (nonce, request_id and proof are fresh each
    attempt, so a digest of the whole body would never repeat). poll:
    pairing_id.
    """
    if operation == "start":
        stable = canonical_json({"csr_pem": state["csr_pem"], "discovery": state["discovery"]})
    elif operation == "poll":
        stable = state["pairing_id"].encode()
    else:
        raise ValueError("unknown operation")
    return hashlib.sha256(stable).hexdigest()


def record_413(state: dict, operation: str) -> dict:
    """Stop persistently after a 413: shown as denied, cleared only by ``pair --new``."""
    rejected = {"operation": operation, "payload_sha256": rejection_digest(operation, state)}
    return {**state, "state": STOPPED_DENIED, "rejected_413": rejected}


def rejected_before_dispatch(state: dict, operation: str) -> bool:
    """Whether this stable payload was already refused with 413 (checked before every send)."""
    rejected = state.get("rejected_413")
    return (
        isinstance(rejected, dict)
        and rejected.get("operation") == operation
        and rejected.get("payload_sha256") == rejection_digest(operation, state)
    )


STOP_BUDGET = "start budget exceeded"
STOP_START_INVALID = "start request could not be built"
STOP_SERVICE_CHANGED = "configured service changed"


def stop_with_reason(state: dict, reason: str) -> dict:
    """Stop (shown as denied, exit 5) with a fixed reason; ``pair --new`` clears it."""
    return {**state, "state": STOPPED_DENIED, "stop_reason": reason}


def stop_for_service_change(state: dict) -> dict:
    """Stop when the configured service changed during a pairing.

    A conflict, or a conflict-recovery poll, stays a CONFLICT and keeps its
    ``last_request``: that is the evidence pin (b) requires, and only an
    explicit owner-authorised replacement may discard it. The reason is
    recorded alongside. Anything else becomes a denied stop.
    """
    if state.get("recovering"):
        state = _stop_in_conflict(state)
    if state["state"] == STOPPED_CONFLICT:
        return {**state, "stop_reason": STOP_SERVICE_CHANGED}
    return stop_with_reason(state, STOP_SERVICE_CHANGED)


def stop_for_budget(state: dict) -> dict:
    """Stop after a start that cannot fit its budget; ``pair --new`` clears it."""
    return stop_with_reason(state, STOP_BUDGET)


def clear_stop(state: dict) -> dict:
    """Apply ``pair --new`` to a stopped (denied) state.

    Starts again with the same key. After a refused service change it also
    explicitly drops the old service's known request, so the next start goes
    to the configured service (with a new key, via ``new_attempt``).
    """
    cleared = deny_cleared(state).state
    if state.get("stop_reason") == STOP_SERVICE_CHANGED:
        cleared.pop("last_request", None)
    return cleared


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


# --------------------------------------------------------------------------
# Read-only show command
# --------------------------------------------------------------------------

# Exit codes for ``--show`` (a published contract for display scripts).
EXIT_CODE_SHOWN = 0  # a current code is shown: pending and not stale
EXIT_ERROR = 1  # any other case, including an invalid status file
EXIT_ENROLLED = 2
EXIT_NONE = 3  # no status file, or pairing disabled
EXIT_STALE = 4  # status file older than STALE_AFTER_S
EXIT_DENIED = 5  # only a local ``pair --new`` clears it
EXIT_CONFLICT = 6  # explicit local recovery or replacement needed
EXIT_WORKING = 7  # keyed, backoff or installing, not stale: no code to show yet
_WORKING_STATES = (KEYED, "backoff", "installing")

SHOW_KEYS = (
    "state",
    "user_code",
    "fingerprint_display",
    "public_key_sha256",
    "verification_uri",
    "expires_at",
    "updated_at",
    "stale",
)
_NONE_SHAPE = {key: None for key in SHOW_KEYS} | {"state": "none", "stale": False}


def show(directory: pathlib.Path, now: float) -> tuple[dict, int]:
    """Project the public status file for display; never writes or locks anything.

    Reads only ``STATUS_FILE``: never ``STATE_FILE`` (the only file holding the
    device_code and key), never discovery, never the network. A missing file
    gives the ``none`` shape (exit 3); an invalid one gives it with exit 1.

    Exit codes: 0 code shown (pending, not stale); 1 error; 2 enrolled;
    3 no status file or disabled; 4 stale; 5 denied; 6 conflict; 7 working
    with no code yet (keyed, backoff or installing, not stale). Enrolled,
    disabled, denied and conflict keep their own codes even when stale, since
    the worker may stop refreshing a terminal state; stale (4) applies only
    to pending, keyed, backoff and installing.
    """
    path = directory / STATUS_FILE
    if not path.is_file():
        return dict(_NONE_SHAPE), EXIT_NONE
    status = read_status(directory)
    if status is None:
        return dict(_NONE_SHAPE), EXIT_ERROR
    stale = is_stale(status, now)
    shown = {key: status[key] for key in SHOW_KEYS if key != "stale"} | {"stale": stale}
    state = status["state"]
    expired = state == WAITING and _parse_rfc3339(status["expires_at"]).timestamp() <= now
    if expired:
        # Never show a code that can no longer be entered.
        shown |= {"user_code": None, "verification_uri": None}
    code = {
        "disabled": EXIT_NONE,
        ENROLLED: EXIT_ENROLLED,
        STOPPED_DENIED: EXIT_DENIED,
        STOPPED_CONFLICT: EXIT_CONFLICT,
    }.get(state)
    if code is None:
        if stale:
            code = EXIT_STALE
        elif state == WAITING and not expired:
            code = EXIT_CODE_SHOWN
        elif state in _WORKING_STATES or expired:
            code = EXIT_WORKING
        else:
            code = EXIT_ERROR
    return shown, code


def _printable(text: str) -> str:
    """Escape control characters so a corrupted file cannot drive the terminal."""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text)


def surface_status() -> dict | None:
    """Return the one status every surface shows (MCP ``fleet_status``, the setup page).

    None while FLEET_PAIRING_DEVICE_ENABLED is off; otherwise
    ``public_status`` of the configured identity directory
    (``settings.FLEET_IDENTITY_DIRECTORY``), so the surfaces cannot read
    different directories. Reads only the status file.
    """
    import time

    from bagel_mcp.settings import settings

    if not settings.FLEET_PAIRING_DEVICE_ENABLED:
        return None
    return public_status(pathlib.Path(settings.FLEET_IDENTITY_DIRECTORY), time.time())


def public_status(directory: pathlib.Path, now: float) -> dict:
    """Return the ``--show --json`` object for other surfaces (MCP, setup page).

    Exactly the show schema: the eight ``SHOW_KEYS``, public fields only, with
    the same hiding (no code while another method holds the lock, none once
    expired). Reads only the status file.
    """
    return show(directory, now)[0]


def _show_lines(shown: dict) -> list[str]:
    labels = (
        ("state", "State"),
        ("user_code", "Code"),
        ("fingerprint_display", "Fingerprint"),
        ("verification_uri", "Enter it at"),
        ("expires_at", "Expires"),
        ("updated_at", "Updated"),
    )
    lines = [
        f"{label}: {_printable(str(shown[key]))}" for key, label in labels if shown[key] is not None
    ]
    if shown["stale"]:
        lines.append("Stale: is Bagel running with device pairing enabled?")
    return lines


def identity_directory() -> pathlib.Path:
    """Resolve ``FLEET_IDENTITY_DIRECTORY`` exactly as Bagel's settings do, side-effect free.

    Importing ``bagel_mcp.settings`` creates the cache directory, which a
    read-only command must not do, so this reads the one setting through a
    model with the same configuration and default (a test pins the two).
    """
    from pydantic_settings import BaseSettings, SettingsConfigDict

    class _IdentitySetting(BaseSettings):
        model_config = SettingsConfigDict(
            case_sensitive=True, env_file=".env", env_file_encoding="utf-8", extra="ignore"
        )
        FLEET_IDENTITY_DIRECTORY: str = str(pathlib.Path.home() / ".bagel" / "identity")

    return pathlib.Path(_IdentitySetting().FLEET_IDENTITY_DIRECTORY)


def request_new(directory: pathlib.Path, now: float) -> tuple[str, int]:
    """Clear a denied or 413-rejected pairing so it starts again with the same key.

    The only mutating command. With no worker running it applies the change
    under the device-pairing lock; with one running (it holds the lock) it
    leaves ``NEW_REQUEST_FILE`` for that worker to apply. A conflict is never
    cleared here: it needs explicit recovery or replacement.
    """
    from filelock import Timeout

    if not (directory / STATE_FILE).is_file():
        return "No device pairing state to restart.", EXIT_ERROR
    try:
        with transaction(directory) as box:
            state = box[0]
            if state["state"] == STOPPED_CONFLICT:
                return "Pairing conflict: use explicit recovery or replacement.", EXIT_ERROR
            if state["state"] != STOPPED_DENIED:
                return "Device pairing is not stopped; nothing to clear.", EXIT_CODE_SHOWN
            box[0] = clear_stop(state)
            write_status(directory, box[0], now, pid=None)
            return "Cleared: device pairing starts again.", EXIT_CODE_SHOWN
    except Timeout:
        from bagel_mcp.sink.publish import identity

        identity._atomic_write(directory / NEW_REQUEST_FILE, b"new\n", mode=0o600)
        return (
            "Queued for the running device-pairing worker; "
            "it applies only if pairing is stopped (denied).",
            EXIT_CODE_SHOWN,
        )
    except (ValueError, OSError):
        return "Could not clear the device pairing state.", EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    """``python -m bagel_mcp.sink.publish.pairing_device (--show [--json] | --new)``."""
    import argparse
    import sys
    import time

    class _Parser(argparse.ArgumentParser):
        # argparse exits 2 on a usage error and 0 after --help; both are
        # published status codes (enrolled, code shown). Always exit 1.
        def exit(self, status: int = 0, message: str | None = None) -> None:
            if message:
                sys.stderr.write(message)
            raise SystemExit(EXIT_ERROR)

    parser = _Parser(
        prog="python -m bagel_mcp.sink.publish.pairing_device",
        description="Show this robot's device-pairing code (read-only), or clear a stop.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--show", action="store_true", help="print the code (read-only)")
    mode.add_argument("--new", action="store_true", help="clear a denied or rejected pairing")
    parser.add_argument("--json", action="store_true", help="print one JSON object (--show)")
    args = parser.parse_args(argv)
    if args.new:
        message, code = request_new(identity_directory(), time.time())
        sys.stdout.write(message + "\n")
        return code
    shown, code = show(identity_directory(), time.time())
    if args.json:
        sys.stdout.write(json.dumps(shown) + "\n")
    else:
        sys.stdout.write("\n".join(_show_lines(shown)) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
