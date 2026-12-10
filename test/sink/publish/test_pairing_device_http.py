"""Device-pairing HTTP client against the TEST-ONLY HTTPS fake: transport pins and full flow."""

import gzip
import json
import random
import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from bagel_mcp.sink.publish import identity, pairing
from bagel_mcp.sink.publish import pairing_device as pd
from bagel_mcp.sink.publish import pairing_device_http as client
from test.sink.publish._fake_device_enroll import (
    FakeConnectProxy,
    FakeServer,
    Injected,
    SilentServer,
)


@pytest.fixture
def server() -> Iterator[FakeServer]:
    with FakeServer() as running:
        yield running


def opts(server: FakeServer) -> dict:
    return {"context": server.client_context()}


def clock() -> pd.Clock:
    return pd.Clock(wall=time.time(), mono=time.monotonic(), boot_id=None, process="p")


def start_once(server: FakeServer, state: dict) -> pd.Step:
    """Fetch a nonce, then start: one dispatch of the worker's start action."""
    reply = client.fetch_nonce(server.url, **opts(server))
    nonce, failure = pd.parse_nonce_response(reply.status, reply.body, reply.headers)
    assert failure is None
    sent = clock()
    started = client.post_start(server.url, pd.start_request(state, nonce), **opts(server))
    return pd.after_start(state, started.status, started.body, started.headers, sent)


def poll_once(server: FakeServer, state: dict) -> pd.Step:
    reply = client.post_poll(server.url, pd.poll_request(state), **opts(server))
    return pd.after_poll(state, pd.classify(reply.status, reply.body, reply.headers), now=clock())


@pytest.fixture
def keyed(tmp_path: Path, server: FakeServer) -> dict:
    return pd.new_attempt(tmp_path / "keygen", server.url)


# -- full flow --------------------------------------------------------------------


def test_full_flow_installs_a_certificate(server: FakeServer, keyed: dict, tmp_path: Path) -> None:
    started = start_once(server, keyed)
    assert started.action == "poll"
    waiting = started.state
    pending = poll_once(server, waiting)
    assert (pending.action, pending.state["pairing_id"]) == ("poll", waiting["pairing_id"])
    # The owner enters the code and confirms the fingerprint shown by the robot.
    review = server.fake.lookup(waiting["user_code"])
    assert server.fake.confirm(review, waiting["public_key_sha256"], True, "acme", "asset-1")
    issued = poll_once(server, pending.state)
    assert issued.action == "install"
    directory = tmp_path / "identity"
    pairing.install(directory, pd.install_pending(issued.state), issued.issued)
    installed = identity.load_identity(directory)
    assert installed.robot == "acme/robot-1"
    # A replayed poll returns the same certificate (lost-response recovery).
    again = poll_once(server, issued.state)
    assert again.issued["cert_pem"] == issued.issued["cert_pem"]


def test_tenant_is_bound_only_at_confirm(server: FakeServer, keyed: dict) -> None:
    waiting = start_once(server, keyed).state
    pending = server.fake.by_pairing[waiting["pairing_id"]]
    assert (pending.tenant, pending.asset_id) == (None, None)
    for _method, _path, _headers, raw in server.fake.requests:
        assert b"tenant" not in raw
        assert b"asset" not in raw
    review = server.fake.lookup(waiting["user_code"])
    assert server.fake.confirm(review, waiting["public_key_sha256"], True, "acme", "asset-1")
    assert (pending.tenant, pending.asset_id) == ("acme", "asset-1")


@pytest.mark.parametrize(
    ("token", "fingerprint", "confirmed"),
    [
        (None, "match", True),  # no review token
        ("valid", "0" * 64, True),  # wrong fingerprint
        ("valid", "match", False),  # fingerprint not confirmed
        ("valid", "match", "yes"),  # not a strict true
    ],
)
def test_confirm_without_the_fingerprint_is_refused(
    server: FakeServer, keyed: dict, token: str | None, fingerprint: str, confirmed: object
) -> None:
    waiting = start_once(server, keyed).state
    review = server.fake.lookup(waiting["user_code"]) if token else None
    fp = waiting["public_key_sha256"] if fingerprint == "match" else fingerprint
    assert not server.fake.confirm(review, fp, confirmed, "acme", "asset-1")
    assert poll_once(server, waiting).action == "poll"


def test_wrong_code_finds_nothing(server: FakeServer, keyed: dict) -> None:
    start_once(server, keyed)
    assert server.fake.lookup("BCDF-GH23") is None


def test_code_used_twice_cannot_confirm_again(server: FakeServer, keyed: dict) -> None:
    waiting = start_once(server, keyed).state
    review = server.fake.lookup(waiting["user_code"])
    assert server.fake.confirm(review, waiting["public_key_sha256"], True, "acme", "a")
    assert server.fake.lookup(waiting["user_code"]) is None
    assert not server.fake.confirm(review, waiting["public_key_sha256"], True, "evil", "b")


def test_denied_stops(server: FakeServer, keyed: dict) -> None:
    waiting = start_once(server, keyed).state
    server.fake.deny(waiting["user_code"])
    step = poll_once(server, waiting)
    assert (step.action, step.state["state"]) == ("stop", pd.STOPPED_DENIED)


def test_refresh_supersedes_the_old_code(server: FakeServer, keyed: dict) -> None:
    first = start_once(server, keyed).state
    refreshed = pd.after_poll(first, pd.Outcome(pd.EXPIRED), random.random).state
    second = start_once(server, refreshed).state
    assert second["public_key_sha256"] == first["public_key_sha256"]
    assert server.fake.lookup(first["user_code"]) is None
    assert poll_once(server, first).state["state"] == pd.STOPPED_DENIED  # superseded
    assert poll_once(server, second).action == "poll"


def test_start_for_an_approved_key_is_a_conflict(server: FakeServer, keyed: dict) -> None:
    waiting = start_once(server, keyed).state
    review = server.fake.lookup(waiting["user_code"])
    server.fake.confirm(review, waiting["public_key_sha256"], True, "acme", "a")
    refreshed = pd.after_poll(waiting, pd.Outcome(pd.EXPIRED), random.random).state
    step = start_once(server, refreshed)
    # One automatic recovery poll of the known request, which is issued.
    assert (step.action, step.state["recovering"]) == ("poll", True)
    assert poll_once(server, step.state).action == "install"


def test_reused_nonce_is_refused(server: FakeServer, keyed: dict) -> None:
    reply = client.fetch_nonce(server.url, **opts(server))
    nonce = reply.body["nonce"]
    body = pd.start_request(keyed, nonce)
    assert client.post_start(server.url, body, **opts(server)).status == 201
    again = pd.start_request({**keyed, "request_id": "f" * 32}, nonce)
    reply = client.post_start(server.url, again, **opts(server))
    assert (reply.status, reply.body) == (400, {"error": "invalid_request"})


# -- request size pins --------------------------------------------------------------


def _max_discovery(char: str) -> dict:
    return {
        "controller_id": "ctl_" + "a" * 32,
        "hostname": char * 200,
        "platform": char * 200,
        "architecture": char * 100,
        "bagel_version": char * 100,
        "build_id": char * 200,
        "vcs_ref": char * 100,
        "container": True,
        "hardware_manufacturer": char * 200,
        "hardware_serial": char * 200,
    }


def test_maximum_length_ascii_start_fits_in_8192_bytes(keyed: dict) -> None:
    nonce = "a" * 255 + "." + "b" * 256  # the 512-byte maximum
    body = pd.start_request({**keyed, "discovery": _max_discovery("x")}, nonce)
    data = client.encode_body(body, client.START_MAX_REQUEST)
    assert len(data) <= client.START_MAX_REQUEST


def test_oversized_start_is_refused_before_sending(server: FakeServer, keyed: dict) -> None:
    # The budget keeps a real start far below 8192; the client still checks
    # the actual bytes of whatever it is handed.
    body = {**pd.start_request(keyed, "a.b"), "csr_pem": "x" * 9000}
    with pytest.raises(client.RequestTooLargeError):
        client.post_start(server.url, body, **opts(server))
    assert not any(path.endswith(pd.START_PATH) for _, path, _, _ in server.fake.requests)


def test_oversized_poll_is_refused_before_sending(server: FakeServer) -> None:
    with pytest.raises(client.RequestTooLargeError):
        client.post_poll(server.url, {"pad": "x" * 5000}, **opts(server))


def test_server_413_on_start_stops_without_resending(server: FakeServer, keyed: dict) -> None:
    server.fake.start_limit = 100
    step = start_once(server, keyed)
    assert (step.action, step.diagnostic) == ("stop", "request too large")
    # No rekey, no new request_id; the rejection is persisted as denied.
    assert step.state["state"] == pd.STOPPED_DENIED
    assert step.state["request_id"] == keyed["request_id"]
    assert step.state["public_key_sha256"] == keyed["public_key_sha256"]
    assert step.state["rejected_413"]["operation"] == "start"
    assert pd.rejected_before_dispatch(step.state, "start")
    starts = [r for r in server.fake.requests if r[1].endswith(pd.START_PATH)]
    assert len(starts) == 1


def test_server_413_on_poll_stops(server: FakeServer, keyed: dict) -> None:
    waiting = start_once(server, keyed).state
    server.fake.poll_limit = 10
    step = poll_once(server, waiting)
    assert step.action == "stop"
    assert step.state["rejected_413"] == {
        "operation": "poll",
        "payload_sha256": pd.rejection_digest("poll", waiting),
    }
    assert pd.rejected_before_dispatch(step.state, "poll")


# -- response pins --------------------------------------------------------------------


def _big(size: int) -> bytes:
    return json.dumps({"status": "authorization_pending", "pad": "x" * size}).encode()


@pytest.mark.parametrize(
    "injected",
    [
        Injected(200, _big(70000)),  # honest Content-Length over the limit
        Injected(200, _big(70000), chunked=True),  # no length at all
        Injected(200, _big(70000), content_length=100),  # misleading length
    ],
)
def test_oversized_or_truncated_poll_response_is_a_protocol_error(
    server: FakeServer, keyed: dict, injected: Injected
) -> None:
    waiting = start_once(server, keyed).state
    server.fake.inject(pd.POLL_PATH, injected)
    reply = client.post_poll(server.url, pd.poll_request(waiting), **opts(server))
    assert reply.body is None
    assert reply.diagnostic in ("response too large", "response is not JSON")
    step = pd.after_poll(waiting, pd.classify(reply.status, reply.body), random.random)
    assert (step.action, step.state["pairing_id"]) == ("poll", waiting["pairing_id"])


def test_nonce_response_is_bounded_at_4096(server: FakeServer) -> None:
    server.fake.inject(pd.NONCE_PATH, Injected(200, b'{"nonce":"' + b"a" * 5000 + b'"}'))
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.body, reply.diagnostic) == (None, "response too large")
    nonce, outcome = pd.parse_nonce_response(reply.status, reply.body)
    assert (nonce, outcome.kind) == (None, pd.PROTOCOL_ERROR)


def test_start_response_is_bounded_at_8192(server: FakeServer, keyed: dict) -> None:
    server.fake.inject(pd.START_PATH, Injected(201, _big(9000)))
    reply = client.fetch_nonce(server.url, **opts(server))
    started = client.post_start(
        server.url, pd.start_request(keyed, reply.body["nonce"]), **opts(server)
    )
    assert (started.body, started.diagnostic) == (None, "response too large")
    step = pd.after_start(keyed, started.status, started.body, started.headers, clock())
    assert (step.action, step.diagnostic) == ("start", "malformed start response")
    assert step.state["public_key_sha256"] == keyed["public_key_sha256"]


def test_compressed_response_is_refused(server: FakeServer) -> None:
    body = gzip.compress(json.dumps({"nonce": "a.b", "expires_in": 300}).encode())
    server.fake.inject(pd.NONCE_PATH, Injected(200, body, headers={"Content-Encoding": "gzip"}))
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.body, reply.diagnostic) == (None, "compressed response refused")


def test_client_asks_for_no_compression(server: FakeServer) -> None:
    client.fetch_nonce(server.url, **opts(server))
    headers = {k.lower(): v for k, v in server.fake.requests[-1][2].items()}
    assert headers["accept-encoding"] == "identity"


def test_non_json_response_is_a_protocol_error(server: FakeServer) -> None:
    server.fake.inject(pd.NONCE_PATH, Injected(200, b"<html>gateway</html>"))
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.status, reply.body, reply.diagnostic) == (200, None, "response is not JSON")


# -- timeouts and TLS --------------------------------------------------------------------


def test_total_deadline_covers_slow_body_reads(server: FakeServer) -> None:
    server.fake.inject(pd.NONCE_PATH, Injected(200, b" " * 3000, delay_s=0.4))
    began = time.monotonic()
    reply = client.fetch_nonce(server.url, total_deadline=0.5, **opts(server))
    assert reply.status == 0
    assert reply.diagnostic == "transport failure"
    assert time.monotonic() - began < 2.0


def test_connect_and_handshake_timeout() -> None:
    with SilentServer() as silent:
        began = time.monotonic()
        reply = client.fetch_nonce(silent.url, connect_timeout=0.3)
        assert reply.status == 0
        assert time.monotonic() - began < 2.0


def test_untrusted_server_certificate_is_refused(server: FakeServer) -> None:
    reply = client.fetch_nonce(server.url)  # the default context does not trust the fake CA
    assert (reply.status, reply.diagnostic) == (0, "transport failure")


def test_connection_refused_is_transient() -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    reply = client.fetch_nonce(f"https://127.0.0.1:{port}", connect_timeout=1)
    assert reply.status == 0
    assert pd.classify(reply.status, reply.body).kind == pd.TRANSIENT


def test_insecure_service_url_is_refused_before_any_connection() -> None:
    reply = client.fetch_nonce("http://fleet.example")
    assert (reply.status, reply.diagnostic) == (0, "insecure service URL")


# -- secrecy -------------------------------------------------------------------------------


def test_reply_repr_and_logs_never_show_the_device_code(
    server: FakeServer, keyed: dict, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("DEBUG"):
        waiting = start_once(server, keyed).state
        reply = client.post_poll(server.url, pd.poll_request(waiting), **opts(server))
    assert waiting["device_code"] not in repr(reply)
    assert waiting["device_code"] not in caplog.text
    assert "PRIVATE KEY" not in caplog.text


def test_no_user_agent_is_sent(server: FakeServer) -> None:
    client.fetch_nonce(server.url, **opts(server))
    assert "user-agent" not in {k.lower() for k in server.fake.requests[-1][2]}


def test_total_deadline_holds_against_a_trickling_server(server: FakeServer) -> None:
    # Ten bytes every 50 ms keeps every socket read alive; only the total
    # deadline can end it.
    server.fake.inject(pd.NONCE_PATH, Injected(200, b" " * 3000, delay_s=0.05, piece_size=10))
    began = time.monotonic()
    reply = client.fetch_nonce(server.url, total_deadline=0.5, **opts(server))
    assert (reply.status, reply.diagnostic) == (0, "transport failure")
    assert time.monotonic() - began < 1.5


def test_body_shorter_than_its_content_length_is_never_accepted(server: FakeServer) -> None:
    body = json.dumps({"nonce": "a.b", "expires_in": 300}).encode()
    server.fake.inject(pd.NONCE_PATH, Injected(200, body, content_length=len(body) + 50))
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.status, reply.body, reply.diagnostic) == (0, None, "truncated response")


def test_total_deadline_holds_when_the_server_sends_connection_close(
    server: FakeServer,
) -> None:
    # "Connection: close" makes http.client detach the socket from the
    # connection; the watchdog must still reach it.
    trickle = Injected(
        200, b" " * 3000, headers={"Connection": "close"}, delay_s=0.05, piece_size=10
    )
    server.fake.inject(pd.NONCE_PATH, trickle)
    began = time.monotonic()
    reply = client.fetch_nonce(server.url, total_deadline=0.5, **opts(server))
    assert (reply.status, reply.diagnostic) == (0, "transport failure")
    assert time.monotonic() - began < 1.5


def test_deeply_nested_json_is_a_protocol_error_not_an_exception(
    server: FakeServer, keyed: dict
) -> None:
    waiting = start_once(server, keyed).state
    nested = b"[" * 10000 + b"]" * 10000  # 20 000 bytes, within the poll limit
    server.fake.inject(pd.POLL_PATH, Injected(200, nested))
    reply = client.post_poll(server.url, pd.poll_request(waiting), **opts(server))
    assert (reply.status, reply.body, reply.diagnostic) == (200, None, "response is not JSON")


# -- round 4: deadline over the whole connection setup, and no escaping exceptions ----


def test_stalled_tls_handshake_returns_within_the_total_deadline() -> None:
    with SilentServer() as silent:  # accepts TCP, never answers the TLS handshake
        began = time.monotonic()
        reply = client.fetch_nonce(silent.url, total_deadline=0.5)  # 5 s connect timeout
        assert (reply.status, reply.diagnostic) == (0, "transport failure")
        assert time.monotonic() - began < 1.5


def test_slow_name_resolution_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow_lookup(*_args: object, **_kwargs: object) -> list:
        time.sleep(3)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", slow_lookup)
    began = time.monotonic()
    reply = client.fetch_nonce("https://fleet.example", total_deadline=0.5)
    assert (reply.status, reply.diagnostic) == (0, "transport failure")
    assert time.monotonic() - began < 1.5


def test_several_unreachable_addresses_share_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unroutable addresses: each connect would wait up to the 5 s connect
    # timeout; together they must still end at the total deadline.
    blackholes = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"10.255.255.{n}", 443)) for n in (1, 2, 3)
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: blackholes)
    began = time.monotonic()
    reply = client.fetch_nonce("https://fleet.example", total_deadline=0.6)
    assert reply.status == 0
    assert time.monotonic() - began < 1.6


def test_unicode_digit_content_length_is_a_protocol_error(server: FakeServer) -> None:
    server.fake.inject(pd.NONCE_PATH, Injected(200, b"{}", content_length="\xb2"))
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.status, reply.body, reply.diagnostic) == (200, None, "invalid Content-Length")


def test_header_bytes_over_16_kib_are_a_protocol_error(server: FakeServer) -> None:
    bulky = {f"X-Pad-{n}": "v" * 1000 for n in range(20)}
    server.fake.inject(pd.NONCE_PATH, Injected(200, b"{}", headers=bulky))
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.status, reply.body, reply.diagnostic) == (
        200,
        None,
        "response headers too large",
    )


def test_more_than_100_headers_is_refused(server: FakeServer) -> None:
    many = {f"X-H-{n}": "v" for n in range(101)}
    server.fake.inject(pd.NONCE_PATH, Injected(200, b"{}", headers=many))
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.status, reply.diagnostic) == (0, "response headers too large")


@pytest.mark.parametrize(
    "url",
    [
        "https://fleet.example:99999",
        "https://:443",
        "https://user@fleet.example",
        "https://user:pw@fleet.example",
        "https://fleet.example?x=1",
        "https://fleet.example#frag",
        "ftp://fleet.example",
    ],
)
def test_invalid_service_urls_are_refused_without_an_exception(url: str) -> None:
    reply = client.fetch_nonce(url)
    assert (reply.status, reply.diagnostic) == (0, "invalid service URL")


def test_non_verifying_tls_context_is_refused(server: FakeServer) -> None:
    import ssl

    lax = ssl.create_default_context()
    lax.check_hostname = False
    lax.verify_mode = ssl.CERT_NONE
    reply = client.fetch_nonce(server.url, context=lax)
    assert (reply.status, reply.diagnostic) == (0, "unverified TLS context refused")
    assert server.fake.requests == []


def test_watchdog_during_tls_reads_never_leaks_an_exception(server: FakeServer) -> None:
    for _ in range(3):
        server.fake.inject(pd.NONCE_PATH, Injected(200, b" " * 3000, delay_s=0.02, piece_size=5))
        reply = client.fetch_nonce(server.url, total_deadline=0.2, **opts(server))
        assert (reply.status, reply.diagnostic) == (0, "transport failure")


@pytest.mark.parametrize(
    "url", ["https://user@fleet.example", "https://fleet.example?x=1", "https://fleet.example#f"]
)
def test_new_attempt_refuses_url_extras(tmp_path: Path, url: str) -> None:
    with pytest.raises(ValueError, match="userinfo"):
        pd.new_attempt(tmp_path, url)


def test_new_attempt_refits_discovery_on_the_same_service_path(tmp_path: Path, keyed: dict) -> None:
    oversized = {**keyed, "discovery": {**keyed["discovery"], "hostname": "\U0001f916" * 40}}
    again = pd.new_attempt(tmp_path, keyed["enroll_url"], previous=oversized)
    assert again["public_key_sha256"] == keyed["public_key_sha256"]
    assert pd.escaped_size(again["discovery"]["hostname"]) <= 200
    assert pd.start_request(again, "a.b")["discovery"] == again["discovery"]


# -- slice 2e: proxy, Host header, one resolver per host ------------------------------


@pytest.fixture
def no_proxy_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_requests_tunnel_through_https_proxy(
    server: FakeServer, no_proxy_env: pytest.MonkeyPatch
) -> None:
    with FakeConnectProxy() as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url)
        reply = client.fetch_nonce(server.url, **opts(server))
        assert reply.status == 200
        assert pd.valid_nonce(reply.body["nonce"])
        port = server.url.rsplit(":", 1)[1]
        assert proxy.requests[0][0] == f"CONNECT 127.0.0.1:{port} HTTP/1.1"
        assert "Proxy-Authorization" not in proxy.requests[0][1]


def test_tls_through_the_proxy_is_verified_against_the_origin(
    server: FakeServer, no_proxy_env: pytest.MonkeyPatch
) -> None:
    with FakeConnectProxy() as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url)
        # The default context does not trust the fake origin's CA: refused
        # even though the proxy tunnel itself succeeded.
        reply = client.fetch_nonce(server.url)
        assert (reply.status, reply.diagnostic) == (0, "transport failure")
        assert len(proxy.requests) == 1


def test_no_proxy_bypasses_the_proxy(server: FakeServer, no_proxy_env: pytest.MonkeyPatch) -> None:
    with FakeConnectProxy() as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url)
        no_proxy_env.setenv("NO_PROXY", "127.0.0.1")
        assert client.fetch_nonce(server.url, **opts(server)).status == 200
        assert proxy.requests == []


def test_proxy_credentials_are_sent_on_connect(
    server: FakeServer, no_proxy_env: pytest.MonkeyPatch
) -> None:
    with FakeConnectProxy() as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url.replace("http://", "http://u%40x:p@"))
        assert client.fetch_nonce(server.url, **opts(server)).status == 200
        import base64

        expected = "Basic " + base64.b64encode(b"u@x:p").decode()
        assert proxy.requests[0][1]["Proxy-Authorization"] == expected


def test_refusing_proxy_has_its_own_diagnostic(
    server: FakeServer, no_proxy_env: pytest.MonkeyPatch
) -> None:
    with FakeConnectProxy("refuse") as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url)
        reply = client.fetch_nonce(server.url, **opts(server))
        assert (reply.status, reply.diagnostic) == (0, "proxy refused the tunnel")


def test_stalling_proxy_is_bounded_by_the_total_deadline(
    server: FakeServer, no_proxy_env: pytest.MonkeyPatch
) -> None:
    with FakeConnectProxy("stall") as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url)
        began = time.monotonic()
        reply = client.fetch_nonce(server.url, total_deadline=0.5, **opts(server))
        assert reply.status == 0
        assert time.monotonic() - began < 1.5


@pytest.mark.parametrize("proxy_url", ["https://proxy.example:3128", "http://proxy.example:99999"])
def test_unsupported_proxy_urls_are_refused(
    server: FakeServer, no_proxy_env: pytest.MonkeyPatch, proxy_url: str
) -> None:
    no_proxy_env.setenv("HTTPS_PROXY", proxy_url)
    reply = client.fetch_nonce(server.url, **opts(server))
    assert (reply.status, reply.diagnostic) == (0, "unsupported proxy")


@pytest.mark.parametrize(("port", "host"), [(443, "fleet.example"), (8443, "fleet.example:8443")])
def test_host_header_omits_only_the_default_port(port: int, host: str) -> None:
    import ssl

    left, right = socket.socketpair()
    try:
        target = client._Target("https", "fleet.example", port, "/v1/x")
        connection = client._http_connection(target, left, ssl.create_default_context())
        connection.request("GET", "/v1/x")
        sent = right.recv(4096).decode()
        assert f"\r\nHost: {host}\r\n" in sent
    finally:
        left.close()
        right.close()


def test_one_resolver_thread_per_host(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()
    calls: list[str] = []

    def stuck_lookup(host: str, *_args: object, **_kwargs: object) -> list:
        calls.append(host)
        release.wait(10)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", stuck_lookup)
    try:
        for _ in range(4):
            reply = client.fetch_nonce("https://slow-dns.example", total_deadline=0.2)
            assert reply.status == 0
        assert calls == ["slow-dns.example"]  # the pending lookup was reused
        client.fetch_nonce("https://other.example", total_deadline=0.2)
        assert calls == ["slow-dns.example", "other.example"]
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while client._LOOKUPS and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client._LOOKUPS == {}  # finished lookups are dropped, not cached
