"""TEST-ONLY HTTPS fake of the fleet service's device-pairing endpoints.

Serves the robot endpoints over TLS with a throwaway CA and models the
human side (lookup and confirm) as Python methods, so tests can drive the
whole flow with Bagel's real client and pure transitions:

- GET nonce: an O11-framed nonce (claims and HMAC, TEST-ONLY key), single use,
  valid for ``nonce_lifetime_s``, ordered by a sequence number.
- POST start: 413 above ``start_limit`` bytes; nonce and proof verified;
  409 for an approved key; a strictly later nonce supersedes the same key's
  pending request; 201 with pairing_id, device_code, user_code.
- POST poll: 413 above ``poll_limit``; proof and device_code verified;
  pending, issued (a real certificate for the robot key), expired, denied.
- lookup(user_code) gives a review token; confirm() requires that token,
  ``fingerprint_confirmed`` and the exact fingerprint, and binds the tenant
  and asset only then.
- ``inject(path, ...)`` replaces the next response on a path with raw bytes,
  headers, chunking or delays, for transport tests.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime
import hashlib
import hmac
import http.server
import ipaddress
import json
import secrets
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from bagel_mcp.sink.publish import pairing_device as pd

HMAC_KEY = bytes(range(32))  # TEST-ONLY


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _validity(builder: x509.CertificateBuilder) -> x509.CertificateBuilder:
    now = datetime.datetime.now(datetime.timezone.utc)
    return builder.not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(
        now + datetime.timedelta(days=1)
    )


class FakeFleetCA:
    """A throwaway CA that signs the server certificate and robot certificates."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        builder = _validity(
            x509.CertificateBuilder()
            .subject_name(_name("TEST ONLY fake fleet CA"))
            .issuer_name(_name("TEST ONLY fake fleet CA"))
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        )
        self.cert = builder.sign(self.key, hashes.SHA256())
        self.pem = self.cert.public_bytes(serialization.Encoding.PEM).decode()

    def issue(self, common_name: str, public_key: object, *, server: bool = False) -> str:
        builder = _validity(
            x509.CertificateBuilder()
            .subject_name(_name(common_name))
            .issuer_name(self.cert.subject)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
        )
        if server:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
        return (
            builder.sign(self.key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
            .decode()
        )


@dataclasses.dataclass
class Pending:
    pairing_id: str
    device_code: str
    user_code: str
    public_key: object
    fingerprint: str
    sequence: int
    deadline: float
    status: str = "pending"  # pending, approved, denied, superseded
    tenant: str | None = None
    asset_id: str | None = None
    issued: dict | None = None


@dataclasses.dataclass
class Injected:
    status: int
    raw: bytes
    headers: dict = dataclasses.field(default_factory=dict)
    chunked: bool = False
    delay_s: float = 0.0
    content_length: int | str | None = None
    piece_size: int = 1024


class FakeDeviceEnroll:
    """State and behaviour of the fake service (see the module docstring)."""

    def __init__(self) -> None:
        self.ca = FakeFleetCA()
        self.lock = threading.Lock()
        self.clock = time.time
        self.nonce_lifetime_s = 300
        self.start_limit = 8192
        self.poll_limit = 4096
        self.sequence = 0
        self.used_nonces: set[str] = set()
        self.by_pairing: dict[str, Pending] = {}
        self.approved_keys: set[str] = set()
        self.reviews: dict[str, str] = {}
        self.injected: dict[str, list[Injected]] = {}
        self.requests: list[tuple[str, str, dict, bytes]] = []

    # -- robot endpoints -------------------------------------------------

    def nonce(self) -> tuple[int, dict]:
        self.sequence += 1
        claims = {
            "issued_at": int(self.clock()),
            "kid": "TEST_ONLY",
            "random": _b64url(secrets.token_bytes(32)),
            "sequence": self.sequence,
            "v": 1,
        }
        payload = pd.canonical_json(claims)
        mac = hmac.new(HMAC_KEY, b"bagel.pairing.device.nonce.v1\n" + payload, hashlib.sha256)
        token = _b64url(payload) + "." + _b64url(mac.digest())
        return 200, {"nonce": token, "expires_in": self.nonce_lifetime_s}

    def _nonce_claims(self, token: object) -> dict | None:
        if not pd.valid_nonce(token):
            return None
        claims_part, mac_part = token.split(".")
        payload = base64.urlsafe_b64decode(claims_part + "=" * (-len(claims_part) % 4))
        mac = hmac.new(HMAC_KEY, b"bagel.pairing.device.nonce.v1\n" + payload, hashlib.sha256)
        if not hmac.compare_digest(_b64url(mac.digest()), mac_part):
            return None
        claims = json.loads(payload)
        if not claims["issued_at"] <= self.clock() < claims["issued_at"] + self.nonce_lifetime_s:
            return None
        return claims

    def start(self, raw: bytes) -> tuple[int, dict]:
        if len(raw) > self.start_limit:
            return 413, {"error": "request_too_large"}
        body = json.loads(raw)
        claims = self._nonce_claims(body.get("nonce"))
        if claims is None or body["nonce"] in self.used_nonces:
            return 400, {"error": "invalid_request"}
        csr = x509.load_pem_x509_csr(body["csr_pem"].encode())
        unsigned = {k: v for k, v in body.items() if k != "proof"}
        if not pd.verify(csr.public_key(), pd.start_envelope(unsigned), body["proof"]):
            return 400, {"error": "invalid_request"}
        self.used_nonces.add(body["nonce"])
        fingerprint = pd.public_key_sha256(csr.public_key())
        if fingerprint in self.approved_keys:
            return 409, {"error": "pairing_conflict"}
        for pending in self.by_pairing.values():
            if pending.fingerprint == fingerprint and pending.status == "pending":
                if claims["sequence"] <= pending.sequence:
                    return 400, {"error": "invalid_request"}
                pending.status = "superseded"
        code = "".join(secrets.choice(pd.USER_CODE_ALPHABET) for _ in range(8))
        pending = Pending(
            pairing_id="dpair_" + secrets.token_hex(16),
            device_code=_b64url(secrets.token_bytes(32)),
            user_code=code[:4] + "-" + code[4:],
            public_key=csr.public_key(),
            fingerprint=fingerprint,
            sequence=claims["sequence"],
            deadline=self.clock() + 600,
        )
        self.by_pairing[pending.pairing_id] = pending
        return 201, {
            "pairing_id": pending.pairing_id,
            "device_code": pending.device_code,
            "user_code": pending.user_code,
            "public_key_sha256": fingerprint,
            "verification_uri": "https://fleet.example/robots",
            "expires_in": 600,
            "interval": 5,
        }

    def poll(self, raw: bytes) -> tuple[int, dict]:
        if len(raw) > self.poll_limit:
            return 413, {"error": "request_too_large"}
        body = json.loads(raw)
        pending = self.by_pairing.get(body.get("pairing_id"))
        unsigned = {k: v for k, v in body.items() if k != "proof"}
        if (
            pending is None
            or not hmac.compare_digest(str(body.get("device_code")), pending.device_code)
            or not pd.verify(pending.public_key, pd.poll_envelope(unsigned), body["proof"])
        ):
            return 400, {"error": "invalid_request"}
        if pending.status in ("denied", "superseded"):
            return 400, {"error": "access_denied"}
        if pending.status == "approved":
            return 200, {"status": "issued", **pending.issued}
        if self.clock() >= pending.deadline:
            return 400, {"error": "expired_token"}
        return 200, {"status": "authorization_pending", "interval": 5}

    # -- human endpoints (signed-in owner), modelled as methods ------------

    def lookup(self, user_code: str) -> str | None:
        for pending in self.by_pairing.values():
            if pending.user_code == user_code and pending.status == "pending":
                token = secrets.token_hex(16)
                self.reviews[token] = pending.pairing_id
                return token
        return None

    def confirm(
        self,
        review_token: str | None,
        public_key_sha256: str,
        fingerprint_confirmed: object,
        tenant: str,
        asset_id: str,
    ) -> bool:
        pending = self.by_pairing.get(self.reviews.pop(review_token or "", ""))
        if (
            pending is None
            or pending.status != "pending"
            or fingerprint_confirmed is not True
            or public_key_sha256 != pending.fingerprint
        ):
            return False
        pending.tenant, pending.asset_id, pending.status = tenant, asset_id, "approved"
        self.approved_keys.add(pending.fingerprint)
        pending.issued = {
            "cert_pem": self.ca.issue(f"{tenant}/robot-1", pending.public_key),
            "ca_pem": self.ca.pem,
            "broker_url": "mqtts://fleet.example:8883",
            "tenant": tenant,
            "robot_id": "robot-1",
            "asset_id": asset_id,
            "installation_id": "inst-1",
            "credential_generation": 1,
            "expires_at": "2099-01-01T00:00:00Z",
        }
        return True

    def deny(self, user_code: str) -> None:
        for pending in self.by_pairing.values():
            if pending.user_code == user_code:
                pending.status = "denied"

    # -- fault injection ---------------------------------------------------

    def inject(self, path: str, response: Injected) -> None:
        self.injected.setdefault(path, []).append(response)


def _handler(fake: FakeDeviceEnroll) -> type[http.server.BaseHTTPRequestHandler]:  # noqa: C901 -- one handler class for the whole fake
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:  # never log bodies
            pass

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(length) if length else b""

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_injected(self, injected: Injected) -> None:
            self.send_response(injected.status)
            for key, value in injected.headers.items():
                self.send_header(key, value)
            if injected.chunked:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                length = injected.content_length
                self.send_header(
                    "Content-Length", str(len(injected.raw) if length is None else length)
                )
            self.end_headers()
            step = injected.piece_size
            for index in range(0, len(injected.raw), step):
                piece = injected.raw[index : index + step]
                if injected.chunked:
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                else:
                    self.wfile.write(piece)
                self.wfile.flush()
                time.sleep(injected.delay_s)
            if injected.chunked:
                self.wfile.write(b"0\r\n\r\n")
            self.close_connection = True

        def _dispatch(self, method: str) -> None:
            raw = self._body() if method == "POST" else b""
            fake.requests.append((method, self.path, dict(self.headers), raw))
            queue = fake.injected.get(self.path)
            if queue:
                self._send_injected(queue.pop(0))
                return
            with fake.lock:
                if method == "GET" and self.path.endswith(pd.NONCE_PATH):
                    status, body = fake.nonce()
                elif method == "POST" and self.path.endswith(pd.POLL_PATH):
                    status, body = fake.poll(raw)
                elif method == "POST" and self.path.endswith(pd.START_PATH):
                    status, body = fake.start(raw)
                else:
                    status, body = 404, {"error": "not_found"}
            self._send(status, body)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

    return Handler


class FakeServer:
    """Run ``FakeDeviceEnroll`` over HTTPS on 127.0.0.1; use as a context manager."""

    def __init__(self) -> None:
        self.fake = FakeDeviceEnroll()
        self._tmp = tempfile.TemporaryDirectory()
        server_key = ec.generate_private_key(ec.SECP256R1())
        cert_pem = self.fake.ca.issue("127.0.0.1", server_key.public_key(), server=True)
        directory = Path(self._tmp.name)
        (directory / "server.crt").write_text(cert_pem)
        (directory / "server.key").write_bytes(
            server_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        self.ca_file = directory / "ca.crt"
        self.ca_file.write_text(self.fake.ca.pem)
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(directory / "server.crt", directory / "server.key")
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(self.fake))
        self.httpd.socket = server_context.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.httpd.server_port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def client_context(self) -> ssl.SSLContext:
        """A verifying client context that trusts only the throwaway CA."""
        return ssl.create_default_context(cafile=str(self.ca_file))

    def __enter__(self) -> FakeServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)
        self._tmp.cleanup()


class SilentServer:
    """Accepts TCP connections and never speaks (for connect/handshake timeouts)."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"https://127.0.0.1:{self.sock.getsockname()[1]}"

    def __enter__(self) -> SilentServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.sock.close()


class FakeConnectProxy:
    """TEST-ONLY HTTP CONNECT proxy on 127.0.0.1: tunnels bytes, or refuses or stalls.

    ``mode`` is "tunnel", "refuse" (407) or "stall" (never answers). Every
    CONNECT request line and its headers are recorded in ``requests``.
    """

    def __init__(self, mode: str = "tunnel") -> None:
        self.mode = mode
        self.requests: list[tuple[str, dict]] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while not self._closing.is_set():
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        received = b""
        while b"\r\n\r\n" not in received:
            chunk = client.recv(1024)
            if not chunk:
                client.close()
                return
            received += chunk
        head = received.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
        headers = dict(line.split(": ", 1) for line in head[1:] if ": " in line)
        self.requests.append((head[0], headers))
        if self.mode == "stall":
            self._closing.wait(30)
            client.close()
            return
        if self.mode == "refuse":
            client.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            client.close()
            return
        host, port = head[0].split()[1].rsplit(":", 1)
        upstream = socket.create_connection((host.strip("[]"), int(port)))
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        for source, sink in ((client, upstream), (upstream, client)):
            threading.Thread(target=self._pipe, args=(source, sink), daemon=True).start()

    @staticmethod
    def _pipe(source: socket.socket, sink: socket.socket) -> None:
        try:
            while chunk := source.recv(4096):
                sink.sendall(chunk)
        except OSError:
            pass
        finally:
            for sock in (source, sink):
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

    def __enter__(self) -> FakeConnectProxy:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._closing.set()
        self.sock.close()
