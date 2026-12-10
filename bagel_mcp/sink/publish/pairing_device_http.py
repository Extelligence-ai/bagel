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

import dataclasses
import http.client
import json
import ssl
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
    if parts.scheme == "https":
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(
            parts.hostname,
            parts.port,
            timeout=connect_timeout,
            context=context or ssl.create_default_context(),
        )
    else:  # only loopback/private or FLEET_DEV_INSECURE, per the URL gate above
        connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=connect_timeout)
    try:
        connection.connect()
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        _set_remaining(connection, started, total_deadline)
        connection.request(method, target, body=data, headers=headers)
        _set_remaining(connection, started, total_deadline)
        response = connection.getresponse()
        reply_headers = {key.lower(): value for key, value in response.getheaders()}
        raw, problem = _read_bounded(connection, response, max_response, started, total_deadline)
    except (OSError, http.client.HTTPException, _DeadlineExceededError):
        return Reply(0, diagnostic="transport failure")
    finally:
        connection.close()
    if problem is None:
        problem = _encoding_problem(reply_headers)
    if problem is not None:
        return Reply(response.status, None, reply_headers, problem)
    if not raw:
        return Reply(response.status, None, reply_headers)
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Reply(response.status, None, reply_headers, "response is not JSON")
    return Reply(response.status, body, reply_headers)


class _DeadlineExceededError(Exception):
    pass


def _set_remaining(
    connection: http.client.HTTPConnection, started: float, total_deadline: float
) -> None:
    remaining = total_deadline - (time.monotonic() - started)
    if remaining <= 0:
        raise _DeadlineExceededError
    if connection.sock is not None:
        connection.sock.settimeout(remaining)


def _read_bounded(
    connection: http.client.HTTPConnection,
    response: http.client.HTTPResponse,
    limit: int,
    started: float,
    total_deadline: float,
) -> tuple[bytes, str | None]:
    """Read at most ``limit`` bytes, whatever Content-Length claims."""
    declared = response.getheader("Content-Length")
    if declared is not None and declared.strip().isdigit() and int(declared) > limit:
        return b"", "response too large"
    chunks: list[bytes] = []
    size = 0
    while True:
        _set_remaining(connection, started, total_deadline)
        chunk = response.read(min(_READ_CHUNK, limit + 1 - size))
        if not chunk:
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
