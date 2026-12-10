"""HTTP client for device-code pairing (method A): bounded, deadline-limited, no retries.

Dormant: nothing imports this module yet. The worker (slice 2e) calls these
functions and hands each ``Reply`` to the pure transitions in
``pairing_device`` (``parse_nonce_response``, ``after_start``,
``classify`` + ``after_poll``). All retry, backoff and deadline policy lives
there; this module only moves bytes, within the "Slice 2 transport pins":

- Request bodies are refused before sending when their UTF-8 JSON exceeds
  ``START_MAX_REQUEST`` (8192) or ``POLL_MAX_REQUEST`` (4096) bytes
  (``RequestTooLargeError``); the nonce GET has no body.
- Response bodies are bounded by the bytes actually read (Content-Length
  absent, chunked or misleading included): ``NONCE_MAX_RESPONSE`` (4096),
  ``START_MAX_RESPONSE`` (8192), ``POLL_MAX_RESPONSE`` (65536). No
  decompression is offered or accepted.
- ``CONNECT_TIMEOUT_S`` (5) for the connection; ``TOTAL_DEADLINE_S`` (15)
  for the whole request including body reads. Neither extends the pending
  lifetime: the caller checks its deadline before every dispatch.

An oversized, compressed or non-JSON response, an invalid Content-Length,
or headers over ``MAX_HEADER_BYTES`` (16 KiB) keep their HTTP status but
have ``body=None`` and a fixed ``diagnostic``, so the transitions treat them
as protocol errors: they never install and never rekey. A truncated body
(shorter than its Content-Length), more than ``MAX_HEADERS`` (100) header
lines, a transport failure or the total deadline give status 0 (transient).
An invalid or insecure service URL, or a TLS context that does not verify
hostnames and certificates, is refused with status 0 before connecting. No
exception escapes an exchange. Bodies and secrets are never logged;
diagnostics are fixed strings.

The total deadline covers every step, including name resolution (run in a
worker thread joined within the remaining budget), each address's connect
(at most ``CONNECT_TIMEOUT_S`` or the remaining budget), and the TLS
handshake (on a socket registered with the deadline watchdog first).
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.client
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Mapping
from urllib.parse import urlsplit

from bagel_mcp.sink.publish import pairing_device as pd

NONCE_MAX_RESPONSE = 4096
START_MAX_RESPONSE = 8192
POLL_MAX_RESPONSE = 65536
START_MAX_REQUEST = 8192
POLL_MAX_REQUEST = 4096
CONNECT_TIMEOUT_S = 5.0
TOTAL_DEADLINE_S = 15.0
_READ_CHUNK = 4096
MAX_HEADERS = 100
MAX_HEADER_BYTES = 16 * 1024


class RequestTooLargeError(ValueError):
    """The serialized request exceeds its contract limit; it was not sent."""


@dataclasses.dataclass(frozen=True)
class Reply:
    """One HTTP exchange, ready for the pure transitions.

    ``status`` is 0 when no usable HTTP response arrived (transport failure,
    TLS failure, or the total deadline). ``body`` is the parsed JSON, or None
    when the body was empty, oversized, compressed, not JSON or truncated.
    """

    status: int
    body: object = dataclasses.field(default=None, repr=False)
    headers: Mapping[str, str] = dataclasses.field(default_factory=dict)
    diagnostic: str | None = None


def encode_body(body: Mapping, limit: int) -> bytes:
    """Serialize ``body`` as compact UTF-8 JSON, refusing it above ``limit`` bytes."""
    data = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode()
    if len(data) > limit:
        raise RequestTooLargeError(f"request is {len(data)} bytes; the limit is {limit}")
    return data


def fetch_nonce(enroll_url: str, **options: object) -> Reply:
    """GET the O11 nonce (no request body)."""
    return _exchange(enroll_url, "GET", pd.NONCE_PATH, None, NONCE_MAX_RESPONSE, **options)


def post_start(enroll_url: str, body: Mapping, **options: object) -> Reply:
    """POST a start body (from ``pairing_device.start_request``)."""
    data = encode_body(body, START_MAX_REQUEST)
    return _exchange(enroll_url, "POST", pd.START_PATH, data, START_MAX_RESPONSE, **options)


def post_poll(enroll_url: str, body: Mapping, **options: object) -> Reply:
    """POST a poll body (from ``pairing_device.poll_request``)."""
    data = encode_body(body, POLL_MAX_REQUEST)
    return _exchange(enroll_url, "POST", pd.POLL_PATH, data, POLL_MAX_RESPONSE, **options)


def _exchange(  # noqa: PLR0913 -- one request, its limits and test hooks
    enroll_url: str,
    method: str,
    path: str,
    data: bytes | None,
    max_response: int,
    *,
    context: ssl.SSLContext | None = None,
    connect_timeout: float = CONNECT_TIMEOUT_S,
    total_deadline: float = TOTAL_DEADLINE_S,
) -> Reply:
    """Run one bounded exchange. Only a ``Reply`` ever comes back: no exception escapes."""
    target, problem = _target(enroll_url, path, context)
    if target is None:
        return Reply(0, diagnostic=problem)
    started = time.monotonic()
    # Every socket created here, plain or TLS, is registered before it can
    # block, so the watchdog can interrupt resolution-free blocking at any
    # point: connect, handshake, request, headers or body.
    sockets: list[socket.socket] = []
    expired, watchdog = _watchdog(sockets, total_deadline)
    clock = _Budget(started, total_deadline, expired)
    try:
        sock = _connect(target, sockets, clock, connect_timeout, context)
        connection = http.client.HTTPConnection(target.host, target.port)
        connection.sock = sock  # already connected (and handshaken) within the budget
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        clock.apply(sockets)
        connection.request(method, target.path, body=data, headers=headers)
        clock.apply(sockets)
        try:
            response = connection.getresponse()
        except (http.client.LineTooLong, http.client.HTTPException) as exc:
            if "header" in str(exc):  # over 100 header lines, or an over-long line
                raise _HeadersTooLargeError from None
            raise
        reply_headers, header_problem = _bounded_headers(response)
        if header_problem is not None:
            return Reply(response.status, None, reply_headers, header_problem)
        raw, problem = _read_bounded(sockets, response, max_response, clock)
        clock.apply(sockets)
    except _TruncatedError:
        return Reply(0, diagnostic="truncated response")
    except _HeadersTooLargeError:
        return Reply(0, diagnostic="response headers too large")
    except Exception:  # the contract: a fixed diagnostic, never an exception
        return Reply(0, diagnostic="transport failure")
    finally:
        watchdog.cancel()
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.close()
    return _reply(response.status, reply_headers, raw, problem)


@dataclasses.dataclass(frozen=True)
class _Target:
    scheme: str
    host: str
    port: int
    path: str


def _target(
    enroll_url: str, path: str, context: ssl.SSLContext | None
) -> tuple[_Target | None, str | None]:
    """Validate the service URL and TLS context up front; never raise."""
    from bagel_mcp.sink.publish import identity

    try:
        parts = urlsplit(enroll_url)
        port = parts.port
    except ValueError:
        return None, "invalid service URL"
    if (
        parts.scheme not in ("https", "http")
        or not parts.hostname
        or parts.username is not None
        or "@" in parts.netloc
        or parts.query
        or parts.fragment
    ):
        return None, "invalid service URL"
    try:
        identity._validate_enroll_url(enroll_url)
    except Exception:  # refused with a fixed diagnostic
        return None, "insecure service URL"
    if context is not None and not (
        context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    ):
        return None, "unverified TLS context refused"
    default_port = 443 if parts.scheme == "https" else 80
    target_path = parts.path.rstrip("/") + path
    return _Target(parts.scheme, parts.hostname, port or default_port, target_path), None


class _Budget:
    """The remaining share of the total deadline, checked at every step."""

    def __init__(self, started: float, total: float, expired: threading.Event) -> None:
        self.started, self.total, self.expired = started, total, expired

    def remaining(self) -> float:
        left = self.total - (time.monotonic() - self.started)
        if left <= 0 or self.expired.is_set():
            raise _DeadlineExceededError
        return left

    def apply(self, sockets: list) -> None:
        left = self.remaining()
        for sock in sockets:
            sock.settimeout(left)


def _resolve(host: str, port: int, clock: _Budget) -> list:
    """Run getaddrinfo in a worker thread, joined within the remaining budget."""
    result: list = []

    def lookup() -> None:
        with contextlib.suppress(OSError):
            result.extend(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(clock.remaining())
    if worker.is_alive():
        raise _DeadlineExceededError
    if not result:
        raise OSError("name resolution failed")
    return result


def _connect(
    target: _Target,
    sockets: list,
    clock: _Budget,
    connect_timeout: float,
    context: ssl.SSLContext | None,
) -> socket.socket:
    """Connect to each resolved address with min(connect timeout, remaining), then TLS."""
    for family, kind, proto, _name, address in _resolve(target.host, target.port, clock):
        sock = socket.socket(family, kind, proto)
        sockets.append(sock)
        try:
            sock.settimeout(min(connect_timeout, clock.remaining()))
            sock.connect(address)
            break
        except OSError:
            with contextlib.suppress(OSError):
                sock.close()
            sockets.remove(sock)
            clock.remaining()  # stop once the budget is spent
    else:
        raise OSError("no address connected")
    if target.scheme != "https":
        return sock
    tls_context = context or ssl.create_default_context()
    wrapped = tls_context.wrap_socket(
        sock, server_hostname=target.host, do_handshake_on_connect=False
    )
    sockets.remove(sock)  # wrapping detached it; the SSLSocket owns the descriptor now
    sockets.append(wrapped)  # registered with the watchdog BEFORE the handshake
    wrapped.settimeout(min(connect_timeout, clock.remaining()))
    wrapped.do_handshake()
    clock.remaining()
    return wrapped


def _watchdog(sockets: list, total_deadline: float) -> tuple[threading.Event, threading.Timer]:
    """Enforce the total deadline even inside a blocking call.

    A peer that trickles bytes faster than any socket timeout keeps a single
    ``recv`` (or handshake) alive; at the deadline this flags the exchange as
    expired and shuts every registered socket down at the OS level. The base
    ``socket.socket.shutdown`` is used even for an SSLSocket: its own
    ``shutdown`` clears the SSL object under a concurrent reader.
    """
    expired = threading.Event()

    def _expire() -> None:
        expired.set()
        for sock in list(sockets):
            with contextlib.suppress(OSError, ValueError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    watchdog = threading.Timer(total_deadline, _expire)
    watchdog.daemon = True
    watchdog.start()
    return expired, watchdog


def _bounded_headers(response: http.client.HTTPResponse) -> tuple[dict, str | None]:
    """Lower-cased headers, refused above ``MAX_HEADER_BYTES`` or ``MAX_HEADERS``."""
    pairs = response.getheaders()
    size = sum(len(key) + len(value) + 4 for key, value in pairs)
    headers = {key.lower(): value for key, value in pairs}
    if len(pairs) > MAX_HEADERS or size > MAX_HEADER_BYTES:
        return {}, "response headers too large"
    return headers, None


def _reply(status: int, headers: dict, raw: bytes, problem: str | None) -> Reply:
    problem = problem or _encoding_problem(headers)
    if problem is not None:
        return Reply(status, None, headers, problem)
    if not raw:
        return Reply(status, None, headers)
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        # RecursionError: deeply nested JSON that still fits the size limit.
        return Reply(status, None, headers, "response is not JSON")
    return Reply(status, body, headers)


class _DeadlineExceededError(Exception):
    pass


class _TruncatedError(Exception):
    """The body ended before its declared Content-Length."""


class _HeadersTooLargeError(Exception):
    """More header lines than http.client accepts."""


def _read_bounded(
    sockets: list,
    response: http.client.HTTPResponse,
    limit: int,
    clock: _Budget,
) -> tuple[bytes, str | None]:
    """Read at most ``limit`` bytes, whatever Content-Length claims.

    Content-Length must be 1-10 ASCII digits; anything else is a protocol
    error. A body that ends before its declared Content-Length is truncated
    and is never accepted, even when the bytes that did arrive parse as JSON.
    """
    declared = response.getheader("Content-Length")
    expected = None
    if declared is not None:
        if not re.fullmatch(r"[0-9]{1,10}", declared.strip()):
            return b"", "invalid Content-Length"
        expected = int(declared.strip())
        if expected > limit:
            return b"", "response too large"
    chunks: list[bytes] = []
    size = 0
    while True:
        clock.apply(sockets)
        chunk = response.read(min(_READ_CHUNK, limit + 1 - size))
        if not chunk:
            if expected is not None and size != expected:
                raise _TruncatedError
            return b"".join(chunks), None
        size += len(chunk)
        if size > limit:
            return b"", "response too large"
        chunks.append(chunk)


def _encoding_problem(headers: Mapping[str, str]) -> str | None:
    encoding = headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity"):
        return "compressed response refused"
    return None
