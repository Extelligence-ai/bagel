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

An oversized, compressed, non-JSON or truncated response keeps its HTTP
status but has ``body=None`` and a fixed ``diagnostic``, so the transitions
treat it as a protocol error: it never installs, never rekeys. A transport
failure or deadline is status 0 (transient). Bodies and secrets are never
logged; diagnostics are fixed strings.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.client
import json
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
    from bagel_mcp.sink.publish import identity

    identity._validate_enroll_url(enroll_url)
    started = time.monotonic()
    parts = urlsplit(enroll_url)
    target = parts.path.rstrip("/") + path
    connection = _connection(parts.scheme, parts.hostname, parts.port, context, connect_timeout)
    # getresponse() detaches the socket from the connection on
    # "Connection: close" or HTTP/1.0, so keep our own reference to it.
    sockets: list[socket.socket] = []
    expired, watchdog = _watchdog(connection, sockets, total_deadline)
    try:
        connection.connect()
        sockets.append(connection.sock)
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        _set_remaining(sockets, started, total_deadline)
        connection.request(method, target, body=data, headers=headers)
        _set_remaining(sockets, started, total_deadline)
        response = connection.getresponse()
        reply_headers = {key.lower(): value for key, value in response.getheaders()}
        raw, problem = _read_bounded(sockets, response, max_response, started, total_deadline)
        if expired.is_set():
            raise _DeadlineExceededError
    except (OSError, http.client.HTTPException, _DeadlineExceededError):
        return Reply(0, diagnostic="transport failure")
    except _TruncatedError:
        return Reply(0, diagnostic="truncated response")
    finally:
        watchdog.cancel()
        connection.close()
    return _reply(response.status, reply_headers, raw, problem)


def _connection(
    scheme: str,
    host: str | None,
    port: int | None,
    context: ssl.SSLContext | None,
    connect_timeout: float,
) -> http.client.HTTPConnection:
    if scheme == "https":
        return http.client.HTTPSConnection(
            host, port, timeout=connect_timeout, context=context or ssl.create_default_context()
        )
    # Only a loopback/private host or FLEET_DEV_INSECURE passes the URL gate here.
    return http.client.HTTPConnection(host, port, timeout=connect_timeout)


def _watchdog(
    connection: http.client.HTTPConnection, sockets: list, total_deadline: float
) -> tuple[threading.Event, threading.Timer]:
    """Enforce the total deadline even inside a blocking read.

    A server that trickles bytes faster than any socket timeout keeps a single
    ``read`` alive; at the deadline this shuts the socket down and flags the
    exchange as expired, whatever the read was doing.
    """
    expired = threading.Event()

    def _expire() -> None:
        expired.set()
        for sock in (*sockets, connection.sock):
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

    watchdog = threading.Timer(total_deadline, _expire)
    watchdog.daemon = True
    watchdog.start()
    return expired, watchdog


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


def _set_remaining(sockets: list, started: float, total_deadline: float) -> None:
    remaining = total_deadline - (time.monotonic() - started)
    if remaining <= 0:
        raise _DeadlineExceededError
    for sock in sockets:
        sock.settimeout(remaining)


def _read_bounded(
    sockets: list,
    response: http.client.HTTPResponse,
    limit: int,
    started: float,
    total_deadline: float,
) -> tuple[bytes, str | None]:
    """Read at most ``limit`` bytes, whatever Content-Length claims.

    A body that ends before its declared Content-Length is truncated and is
    never accepted, even when the bytes that did arrive parse as JSON.
    """
    declared = response.getheader("Content-Length")
    expected = int(declared) if declared is not None and declared.strip().isdigit() else None
    if expected is not None and expected > limit:
        return b"", "response too large"
    chunks: list[bytes] = []
    size = 0
    while True:
        _set_remaining(sockets, started, total_deadline)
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
