"""MqttPublisher: one robot's QoS-1 MQTT session to a fleet broker.

paho is imported lazily (via _paho) so this module never trips the
package's no-eager-import invariant; require_fleet() remains the gate.
"""

import collections
import functools
import json
import logging
import threading
import time
import weakref
from urllib.parse import urlparse

from bagel_mcp.sink.publish import require_fleet
from bagel_mcp.sink.publish.publisher import LWT_PAYLOAD, Publisher, PublishError, wire_topic

_DEFAULT_PORTS = {"mqtts": 8883, "mqtt": 1883}


def _paho() -> object:
    """Import and return the paho MQTT client module (lazy; test seam)."""
    import paho.mqtt.client as paho_client

    return paho_client


def _dump(payload: dict) -> str:
    """Serialize a payload dict to compact JSON."""
    return json.dumps(payload, separators=(",", ":"))


_TRUNCATED_PAYLOAD_MAX_BYTES = 200

# How long a selftest-side subscribe waits for the broker's SUBACK.
_SUBACK_TIMEOUT_S = 5.0

# paho rc values after which a PUBACK can still arrive for the message:
# MQTT_ERR_SUCCESS (0) and MQTT_ERR_NO_CONN (4) -- paho 2.1 keeps a QoS 1
# publish made while disconnected and resends it after reconnecting.
_PUBACK_STILL_EXPECTED_RCS = (0, 4)

# Sentinel for "no PUBACK reason recorded for this mid".
_MISSING_REASON = object()

# MQTT reason codes at or above this value are failures.
_REASON_FAILURE_MIN = 0x80


def _message_info(client: object, mid: int) -> object | None:
    """Return paho's `MQTTMessageInfo` for the in-flight `mid`, or None.

    paho calls on_publish while the message is still in `_out_messages`
    (it is popped right after), so the PUBACK reason can be tagged with the
    exact publish it answers. None when unavailable (another paho version,
    or a test double): the reader then falls back to FIFO order per mid.
    """
    try:
        message = client._out_messages.get(mid)  # type: ignore[attr-defined]
    except Exception:
        return None
    return getattr(message, "info", None)


def _is_published(info: object) -> bool:
    """`info.is_published()`, but False instead of raising.

    paho's `MQTTMessageInfo.is_published()` raises RuntimeError when the
    publish failed locally (e.g. "client is not currently connected"); on the
    publish path that must surface as a `PublishError`, never escape raw.
    """
    try:
        return bool(info.is_published())  # type: ignore[attr-defined]
    except (RuntimeError, ValueError):
        return False


def _reason_failed(code: object) -> bool:
    """Return whether an MQTT reason code (paho `ReasonCode` or int) is a failure.

    MQTT 5 reason codes of 0x80 and above are failures (e.g. 0x87 "Not
    authorized" on a PUBACK or SUBACK). paho's `ReasonCode` exposes
    `is_failure`; a plain int (a test double, or a v3 granted-QoS byte where
    0x80 is the failure value) is compared directly.
    """
    is_failure = getattr(code, "is_failure", None)
    if isinstance(is_failure, bool):
        return is_failure
    try:
        return int(code) >= _REASON_FAILURE_MIN  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return False


def _parse_heartbeat_payload(raw: bytes) -> dict:
    """Parse a heartbeat-topic payload; fail CLOSED on anything but a JSON object.

    Codex round 3 follow-up (PR #214, P2, comment 3927023413's sibling
    finding): `wait_for_retained_heartbeat` used to treat an unparsable
    payload (garbage bytes, or valid JSON that isn't an object -- e.g. a
    bare array) the same as "nothing retained" and let the selftest
    proceed. That is backwards: SOMETHING is retained on the robot's own
    heartbeat topic and this process cannot tell what it means, so the safe
    default is to refuse, not to guess "safe".

    Used ONLY by `wait_for_retained_heartbeat` (the bounded, one-shot,
    START-only probe against the retained heartbeat state) -- NOT by
    `MqttPublisher.watch_live_session`'s ongoing mid-run watch (Codex
    round 3 follow-up, PR #214 P1, comment 3928569268): that watch is
    content-agnostic by design (ANY message on either watched topic is,
    by construction via `noLocal`/`retainHandling=2`, already proof of a
    genuinely different live session -- see its own docstring), so it has
    nothing left to parse.

    Raises:
        PublishError: `raw` isn't valid UTF-8 JSON, or parses to something
            other than a JSON object. The message names the truncated raw
            payload (capped at 200 bytes) for diagnosis, without risking an
            unbounded error message for a pathological payload.

    """
    truncated = raw[:_TRUNCATED_PAYLOAD_MAX_BYTES]
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PublishError(f"heartbeat topic: unparsable retained payload: {truncated!r}") from exc
    if not isinstance(parsed, dict):
        raise PublishError(f"heartbeat topic: retained payload is not a JSON object: {truncated!r}")
    return parsed


class _AckState:
    """PUBACK/SUBACK bookkeeping for ONE paho client (never shared across reconnects).

    Keyed per client so a `connect()` that replaces the client cannot clear
    or confuse the acknowledgements an in-flight call on the old client is
    still waiting to read.

    - `puback`: (message info, PUBACK reason) pairs by mid, oldest first,
      appended by on_publish; the info tag lets `_take_puback` match a
      reason to its own publish even across a mid wrap.
      paho calls on_publish BEFORE it marks the message info published, so a
      reader that looks only after `is_published()` finds its own reason at
      the front even if the 16-bit mid has since been reused by a later
      publish. A publish that gave up waiting parks its mid in
      `puback_abandoned` so its late PUBACK is dropped instead of lingering.
    - `suback`: SUBACK reason lists by mid, written by on_subscribe under
      `cond`. A mid whose wait timed out is parked in `abandoned` so its late
      SUBACK is dropped, not left for a future subscribe that reuses the mid.
    """

    def __init__(self) -> None:
        """Start with no recorded acknowledgements."""
        self.lock = threading.Lock()
        self.puback: dict[int, collections.deque[object]] = {}
        self.puback_abandoned: set[int] = set()
        self.cond = threading.Condition()
        self.suback: dict[int, collections.deque[list[object]]] = {}
        self.abandoned: set[int] = set()


class LiveSessionWatch:
    """Handle from `MqttPublisher.watch_live_session()`: an ONGOING probe.

    Codex round 3 follow-up (PR #214, P1, comment 3927287968's own
    follow-up): `wait_for_retained_heartbeat` only ever looks at the
    heartbeat topic's state at ONE moment (subscribe, wait a bounded
    window, unsubscribe) -- exactly the state at the START of a
    `run_selftest` call. A live `FleetService` that RESUMES partway through
    a (multi-second, `interval_s`-spaced) selftest run reopens the same
    schema-pollution window the original START-only check was meant to
    close: nothing about a START check tells `run_selftest` that a session
    connected a moment ago.

    `watch_live_session()` instead keeps BOTH the heartbeat AND schema
    topic subscriptions open for as long as the caller wants (until
    `.stop()`), so `.detected` (a `threading.Event`) can be set by ANY
    message arriving on EITHER topic for the life of the watch, not just
    the one seen at subscribe time -- covering exactly the "live session
    appears mid-run" case. `run_selftest` polls `.detected.is_set()`
    between batches and before the heartbeat/event publishes, aborting the
    instant it's set.

    Codex round 3 follow-up (PR #214, P1, comment 3928569268): watching
    ONLY the heartbeat topic missed a real failure chain -- a resuming
    `FleetService`'s heartbeat thread can block indefinitely in
    `spool.stats()` on the exclusive lock this selftest run holds, so it
    may never emit the `online: true` beat the original watch depended on,
    while its ROUTER (a separate, lock-free pending/reconnect path)
    reconnects and republishes the live schema regardless. Watching BOTH
    topics -- and, per that same comment, watching for the pollution ACT
    ITSELF rather than parsing message content (see
    `MqttPublisher.watch_live_session`'s own docstring for the
    `noLocal`/`retainHandling` reasoning that makes "any delivery = abort"
    safe) -- closes that gap independent of whatever lock a resuming
    service happens to be stuck behind.

    `.stop()` unsubscribes both topics and restores the client's prior
    `on_message` handler; idempotent (a second call is a no-op), mirroring
    `close()`'s own idempotency contract.
    """

    def __init__(
        self, *, client: object, topics: tuple[str, ...], previous_on_message: object
    ) -> None:
        """Store the subscribed client/topics and the handler to restore on `.stop()`."""
        self.detected = threading.Event()
        self._client = client
        self._topics = topics
        self._previous_on_message = previous_on_message
        self._stopped = False

    def stop(self) -> None:
        """Unsubscribe both topics and restore the client's prior `on_message` handler.

        Idempotent. Best-effort across both topics: an `unsubscribe`
        failure on the first topic does not skip the second, and the
        `on_message` handler is always restored in a `finally`.
        """
        if self._stopped:
            return
        self._stopped = True
        try:
            for topic in self._topics:
                self._client.unsubscribe(topic)
        finally:
            self._client.on_message = self._previous_on_message


def _finalize(client: object) -> None:
    """Best-effort teardown for a garbage-collected publisher's client."""
    if client is None:
        return
    try:
        client.loop_stop()
        client.disconnect()
    except Exception:
        logging.debug("Best-effort teardown of an abandoned MQTT client failed")


def _weak_callback(method: object) -> object:
    """Wrap a bound method so the paho client does not keep its publisher alive.

    The finalizer holds the client strongly; if the client's callbacks held
    the publisher strongly too, the publisher (and the client, with its
    queued messages) could never be collected.
    """
    ref = weakref.WeakMethod(method)

    def _callback(*args: object, **kwargs: object) -> object:
        target = ref()
        return None if target is None else target(*args, **kwargs)

    return _callback


def _serialized(method: object) -> object:
    """Run a client-lifecycle method under the publisher's lifecycle lock.

    connect(), close() and disconnect_without_publishing() each swap
    ``_client`` and the finalizer; interleaved, one could retire or disarm
    the client the other just installed.
    """

    @functools.wraps(method)
    def _locked(self: "MqttPublisher", *args: object, **kwargs: object) -> object:
        with self._lifecycle:
            return method(self, *args, **kwargs)

    return _locked


def _drop_callbacks(client: object) -> None:
    """Detach this publisher's callbacks from a client it no longer owns."""
    for name in ("on_disconnect", "on_publish", "on_subscribe"):
        try:
            setattr(client, name, None)
        except Exception:
            logging.debug("Could not clear %s on a retired MQTT client", name)


class MqttPublisher(Publisher):
    """Publish fleet messages over MQTT with mTLS options and a retained last-will."""

    def __init__(  # noqa: PLR0913
        self,
        broker_url: str,
        tenant: str,
        robot: str,
        *,
        tls_ca_certs: str | None = None,
        tls_certfile: str | None = None,
        tls_keyfile: str | None = None,
        username: str | None = None,
        password: str | None = None,
        keepalive_s: int = 30,
        client_id_suffix: str = "",
        retain_messages: bool = True,
    ) -> None:
        """Parse `broker_url` and stash connection options; does not connect.

        Args:
            broker_url: `mqtts://host[:port]` (TLS, default port 8883) or
                `mqtt://host[:port]` (plain, default port 1883).
            tenant: Tenant id used in the wire topic namespace.
            robot: Robot id used in the wire topic namespace and client id.
            tls_ca_certs: Path to a CA bundle for TLS.
            tls_certfile: Path to a client certificate for mTLS.
            tls_keyfile: Path to a client private key for mTLS.
            username: Broker username, if auth is required.
            password: Broker password, if auth is required.
            keepalive_s: MQTT keepalive interval in seconds.
            client_id_suffix: Appended to the deterministic
                `bagel/{tenant}/{robot}` client id (see `connect()`).
                Defaults to `""` (the live service's id, unchanged). The
                selftest CLI passes `"/selftest"` here (Codex round 3
                follow-up, PR #214 P2 on comment 3925391258): the live
                service's `MqttPublisher` and the selftest's both derive the
                SAME client id from the same `(tenant, robot)` pair, and
                MQTT brokers kick the existing session when a NEW connection
                claims an already-connected client id -- so running the
                selftest against an enrolled robot's `mqtts://` broker,
                while that robot's real streaming service is also
                connected, would silently DISPLACE (disconnect) the live
                session. Cloud confirmed ACLs key on the cert CN, not the
                client id, so appending a suffix here is free -- it doesn't
                touch authorization. Still fully deterministic (no
                randomness): the same `(tenant, robot, suffix)` always
                produces the same id, preserving the reconnect-displacement
                semantics the id's own determinism exists for (see
                `connect()`'s comment) -- it just puts the selftest in its
                own, separate client-id namespace instead of the live
                service's. `"/"`, not `"-"` (Codex round 3 follow-up, PR
                #214 P2 on comment 3927231074): a hyphen suffix
                reintroduces exactly the hyphen-injectivity ambiguity the
                `"/"` delimiter between tenant/robot was already fixed for
                (see `connect()`'s comment) -- robot `"r7"` suffixed
                `"-selftest"` would collide with a robot actually NAMED
                `"r7-selftest"`. `"/"` is outside both id charsets (robot
                ids match `^[a-z0-9][a-z0-9_-]{0,62}$`), so it's provably
                collision-free the same way.
            retain_messages: When `False`, forces `retain=False` on every
                publish (schema, heartbeat, and `close()`'s clean-stop
                beat) and skips arming a last-will entirely (see
                `connect()`). Defaults to `True` (the live service's
                behavior, unchanged -- retained schema/heartbeat/LWT are
                load-bearing there: a
                late subscriber must be able to decode live batches and
                see current liveness without waiting for the next publish).
                The selftest CLI passes `False` (Codex round 3 follow-up,
                PR #214 P1 on comment 3927023413): it keeps publishing AS
                the robot (client-id suffix aside, cert-CN ACLs make an
                isolated identity a non-starter -- see `client_id_suffix`
                above), so its retained publishes would otherwise linger
                on the SAME shared robot topics with nothing to overwrite
                them once the run ends -- its fixture schema staying
                retained until the live service's next reconnect (a late
                subscriber decodes live batches against the WRONG schema
                in the meantime), and its `close()` beat leaving a
                retained `online: false` (the robot looks dead until the
                next live beat). Retention is not load-bearing for
                conformance -- the validator subscribes before/during the
                run, and the wire contract's §10 sequence is about
                ordering and shape, not retention -- so going fully
                non-retained costs the selftest nothing.

        Raises:
            ValueError: If `broker_url`'s scheme is not `mqtt` or `mqtts`, or it has
                no host.

        """
        parsed = urlparse(broker_url)
        if parsed.scheme not in _DEFAULT_PORTS or not parsed.hostname:
            raise ValueError(
                f"broker_url scheme must be mqtt:// or mqtts:// with a host: {broker_url!r}"
            )
        self._host = parsed.hostname
        self._port = parsed.port or _DEFAULT_PORTS[parsed.scheme]
        self._use_tls = parsed.scheme == "mqtts" or any((tls_ca_certs, tls_certfile, tls_keyfile))
        self._tenant = tenant
        self._robot = robot
        self._client_id_suffix = client_id_suffix
        self._retain_messages = retain_messages
        self._tls = {"ca_certs": tls_ca_certs, "certfile": tls_certfile, "keyfile": tls_keyfile}
        self._username = username
        self._password = password
        self._keepalive_s = keepalive_s
        self._client: object = None
        # Set while our own close() is tearing the client down, so the
        # synchronous on_disconnect fire that a clean disconnect() triggers
        # (see _on_disconnect docstring) doesn't count as a reconnect event.
        self._closing = False
        self.reconnects = 0
        # Ack bookkeeping per paho client (see `_AckState`); weak keys so a
        # replaced client's state goes with it.
        self._acks: weakref.WeakKeyDictionary[object, _AckState] = weakref.WeakKeyDictionary()
        self._finalizer = weakref.finalize(self, _finalize, None)
        self._lifecycle = threading.RLock()

    def set_tls(
        self,
        *,
        tls_ca_certs: str | None,
        tls_certfile: str | None,
        tls_keyfile: str | None,
    ) -> None:
        """Atomically replace the TLS material used by the NEXT `connect()`.

        Assigns a brand-new dict to `self._tls` rather than mutating the
        existing one in place -- a single reference assignment is safe
        against a background thread (e.g. `StreamRouter`'s reconnect loop)
        reading `self._tls` mid-`connect()`; it always sees either the
        fully-old or the fully-new dict, never a half-updated mix. This
        exists for the certificate-renewal path (see `identity.renew()`'s
        docstring): once a renewal has rotated the cert/key files on disk,
        this is the seam that tells the LIVE publisher about the new paths
        before its next reconnect, so it doesn't keep trying (and failing)
        to load the now-deleted old files.

        Does not itself force a reconnect or touch an already-open
        connection -- the currently connected client, if any, keeps running
        on the old material until its own next `connect()` call.
        """
        self._tls = {
            "ca_certs": tls_ca_certs,
            "certfile": tls_certfile,
            "keyfile": tls_keyfile,
        }

    @_serialized
    def connect(self) -> None:
        """Build the paho client, arm the last-will, and connect.

        Enforces the fleet gate first, so a disabled or not-installed fleet
        subsystem never imports paho or opens a socket. If already connected
        to a prior client, tears it down before building the replacement
        (connect() is idempotent-with-replacement).
        """
        require_fleet()
        previous = self._client
        if previous is not None:
            # Same _closing gate as close(): tearing down the prior client
            # here is our own doing, not an unexpected drop. If the prior
            # client's socket is still live (e.g. we are replacing it after
            # a wait_for_publish timeout, not a broker-side drop), paho can
            # fire on_disconnect synchronously from this teardown, and it
            # must not count as a reconnect.
            self._closing = True
            try:
                _finalize(previous)
            finally:
                self._closing = False
            self._retire_client(previous)
            self._client = None
        paho = _paho()
        client = paho.Client(
            callback_api_version=paho.CallbackAPIVersion.VERSION2,
            # "/" is outside both id charsets (robot ids match
            # ^[a-z0-9][a-z0-9_-]{0,62}$; tenant ids are Cognito-derived
            # without "/"), so this delimiter is provably collision-free --
            # unlike the old "bagel-{tenant}-{robot}" hyphen join, where
            # ("acme-west", "r7") and ("acme", "west-r7") both produced
            # "bagel-acme-west-r7" (Codex review). Mirrors the cert CN's
            # delimiter. Must stay deterministic per (tenant, robot,
            # client_id_suffix): reconnect displacement semantics depend on
            # it. `client_id_suffix` defaults to "" (unchanged live-service
            # id); the selftest CLI passes "-selftest" so it never displaces
            # the live service's own session on the same broker (see
            # `__init__`'s docstring).
            client_id=f"bagel/{self._tenant}/{self._robot}{self._client_id_suffix}",
            protocol=paho.MQTTv5,
        )
        # No LWT at all when `retain_messages` is False (Codex round 3
        # follow-up, PR #214 P1 on comment 3927023413): `will_set` exists to
        # tell subscribers the ROBOT went offline unexpectedly, RETAINED so
        # a late subscriber still sees it -- neither half of that applies to
        # an ephemeral, non-retained session like the selftest's. It isn't
        # "the robot" going offline, just a diagnostic run ending, and
        # arming even a non-retained will would still momentarily publish a
        # confusing "offline" blip on the SHARED robot heartbeat topic to
        # anyone watching live if this session ever dropped uncleanly.
        # Simplest and safest: skip arming a will at all for this mode,
        # rather than merely un-retaining it.
        if self._retain_messages:
            client.will_set(
                wire_topic(self._tenant, self._robot, "heartbeat"),
                _dump(LWT_PAYLOAD),
                qos=1,
                retain=True,
            )
        if self._use_tls:
            client.tls_set(**self._tls)
        if self._username is not None:
            client.username_pw_set(self._username, self._password)
        client.on_disconnect = _weak_callback(self._on_disconnect)
        client.on_publish = _weak_callback(self._on_publish)
        client.on_subscribe = _weak_callback(self._on_subscribe)
        self._acks[client] = _AckState()
        client.connect(self._host, self._port, self._keepalive_s)
        client.loop_start()
        self._client = client
        # Re-register the finalizer against the live client, holding no ref to self.
        self._finalizer.detach()
        self._finalizer = weakref.finalize(self, _finalize, client)

    def _retire_client(self, client: object) -> None:
        """Release a torn-down client: no finalizer or callback keeps it reachable.

        Detaches the finalizer only while it still targets ``client``, so a
        replacement's finalizer is never disarmed. Callers hold
        ``_lifecycle``.
        """
        registered = self._finalizer.peek()
        if registered is not None and registered[2] and registered[2][0] is client:
            self._finalizer.detach()
        _drop_callbacks(client)

    def _on_disconnect(
        self,
        client: object,
        userdata: object,
        disconnect_flags: object,
        reason_code: object,
        properties: object = None,
    ) -> None:
        """Paho VERSION2 on_disconnect hook: `(client, userdata, flags, reason, props)`.

        Verified against the installed paho 2.1.0 source
        (paho/mqtt/client.py, CallbackOnDisconnect_v2 / _do_on_disconnect):
        the VERSION2 callback always receives exactly these five positional
        args. Confirmed paho fires this callback even for a deliberate,
        clean close() -- our close() calls loop_stop() (which nulls the
        client's background thread) then disconnect(); with no background
        thread running, disconnect()'s outgoing DISCONNECT packet is written
        synchronously on the calling thread, and paho's packet-write path
        invokes on_disconnect right there. So a clean close is
        indistinguishable from an unexpected drop unless we gate on it
        ourselves: self._closing (set for the duration of our close()) is
        that gate, so `reconnects` counts only disconnects we didn't ask for.

        Never raises: a broker-thread callback that raises would only get
        logged and swallowed by paho itself, so any exception here is
        caught rather than relying on that.
        """
        try:
            if not self._closing:
                self.reconnects += 1
        except Exception:
            logging.debug("on_disconnect handler failed", exc_info=True)

    def _on_publish(
        self,
        client: object,
        userdata: object,
        mid: int,
        reason_code: object = 0,
        properties: object = None,
    ) -> None:
        """Paho VERSION2 on_publish hook: record the PUBACK reason for `mid`."""
        acks = self._acks.get(client)
        if acks is not None:
            with acks.lock:
                if mid in acks.puback_abandoned:
                    acks.puback_abandoned.discard(mid)
                    return
                acks.puback.setdefault(mid, collections.deque()).append(
                    (_message_info(client, mid), reason_code)
                )

    def _on_subscribe(
        self,
        client: object,
        userdata: object,
        mid: int,
        reason_codes: object = (),
        properties: object = None,
    ) -> None:
        """Paho VERSION2 on_subscribe hook: record the SUBACK reasons for `mid`."""
        acks = self._acks.get(client)
        if acks is None:
            return
        with acks.cond:
            if mid in acks.abandoned:
                acks.abandoned.discard(mid)
                return
            acks.suback.setdefault(mid, collections.deque()).append(
                list(reason_codes)  # type: ignore[call-overload]
            )
            acks.cond.notify_all()

    def _subscribe_acked(self, topics: tuple[str, ...], options: object) -> None:
        """Subscribe `topics` in ONE SUBSCRIBE packet and wait for a successful SUBACK.

        One packet, not one per topic: waiting for each SUBACK before sending
        the next subscribe would leave a broker round trip in which a live
        session's publish on a later topic goes unseen by the watch.

        Raises:
            PublishError: paho refused the subscribe locally, no SUBACK
                arrived within `_SUBACK_TIMEOUT_S`, or the broker's SUBACK
                carries a failure reason (e.g. an ACL denial). A probe whose
                subscription the broker refused would otherwise read as "no
                live session" and let the selftest publish into the robot's
                live namespace.

        """
        topic = ", ".join(topics)
        client = self._client
        acks = self._acks[client]
        with acks.cond:
            # Held across subscribe() so the loop thread's on_subscribe cannot
            # run before a reused mid is cleared from the abandoned set.
            stale = {key: len(queue) for key, queue in acks.suback.items()}
            rc, mid = client.subscribe(  # type: ignore[attr-defined]
                [(name, options) for name in topics]
            )
            if rc != 0 or mid is None:
                raise PublishError(f"{topic}: subscribe failed (rc={rc})")
            acks.abandoned.discard(mid)
            # Answers recorded before this SUBSCRIBE was sent belong to an
            # earlier use of a reused mid, never to this subscription.
            for _ in range(stale.get(mid, 0)):
                acks.suback[mid].popleft()
            if mid in acks.suback and not acks.suback[mid]:
                del acks.suback[mid]
            acked = acks.cond.wait_for(lambda: mid in acks.suback, timeout=_SUBACK_TIMEOUT_S)
            queue = acks.suback.get(mid)
            reasons = queue.popleft() if queue else None
            if queue is not None and not queue:
                del acks.suback[mid]
            if not acked:
                acks.abandoned.add(mid)
        if not acked:
            raise PublishError(f"{topic}: no SUBACK within {_SUBACK_TIMEOUT_S}s")
        if (
            not reasons
            or len(reasons) != len(topics)
            or any(_reason_failed(code) for code in reasons)
        ):
            raise PublishError(f"{topic}: broker refused subscription ({reasons})")

    @property
    def connected(self) -> bool:
        """Return whether the underlying paho client reports itself connected."""
        client = self._client  # read once: connect() can clear it concurrently
        return bool(client is not None and client.is_connected())

    def publish(
        self, kind: str, payload: dict, *, retain: bool = False, timeout_s: float = 10.0
    ) -> None:
        """Publish `payload` as JSON at QoS 1 on the wire topic for `kind`.

        `retain` is forced to `False` when `self._retain_messages` is
        `False` regardless of what the caller (e.g. `Publisher.
        publish_schema`/`publish_heartbeat`, which always call with
        `retain=True`) requested -- see `__init__`'s `retain_messages`
        docstring for why the selftest needs this.
        """
        client = self._client
        if client is None:
            raise PublishError("publisher is not connected")
        acks = self._acks[client]
        topic = wire_topic(self._tenant, self._robot, kind)
        effective_retain = retain and self._retain_messages
        info = client.publish(topic, _dump(payload), qos=1, retain=effective_retain)
        try:
            try:
                info.wait_for_publish(timeout=timeout_s)
            except Exception as exc:
                raise PublishError(f"{topic}: not acknowledged within {timeout_s}s: {exc}") from exc
            if info.rc != 0 or not _is_published(info):
                raise PublishError(f"{topic}: publish failed (rc={info.rc})")
        finally:
            # A completed QoS 1 publish only means a PUBACK arrived; under
            # MQTT 5 the PUBACK can carry a failure reason (e.g. 0x87 not
            # authorized). paho records the reason before marking the message
            # published, so ours is the oldest queued for this mid. On a
            # failure path with nothing queued yet, the mid is parked so a late
            # PUBACK is dropped rather than left for a reused mid.
            reason = self._take_puback(acks, info)
        if reason is _MISSING_REASON:
            raise PublishError(f"{topic}: no PUBACK reason recorded")
        if _reason_failed(reason):
            raise PublishError(f"{topic}: broker rejected publish ({reason})")

    @staticmethod
    def _take_puback(acks: _AckState, info: object) -> object:
        """Pop this publish's PUBACK reason, or park the mid.

        Prefers the entry tagged with this very `info` object (so a reader
        that stalled across a 16-bit mid wrap still gets its own reason, not
        a later publish's); falls back to the oldest untagged entry. The mid
        is parked when a PUBACK can still arrive: the message was sent
        (`rc == 0`), or paho queued it while disconnected (MQTT_ERR_NO_CONN:
        paho 2.1 keeps QoS 1 messages and resends them after a reconnect).
        After any other local failure no PUBACK can arrive, and parking would
        poison a later reuse of the mid.
        """
        mid = getattr(info, "mid", None)
        with acks.lock:
            queue = acks.puback.get(mid)
            if queue:
                entry = next((e for e in queue if e[0] is info), None)
                if entry is None:
                    entry = next((e for e in queue if e[0] is None), None)
                if entry is not None:
                    queue.remove(entry)
                    if not queue:
                        del acks.puback[mid]
                    return entry[1]
            if (
                mid is not None
                and getattr(info, "rc", 1) in _PUBACK_STILL_EXPECTED_RCS
                and not _is_published(info)
            ):
                acks.puback_abandoned.add(mid)
            return _MISSING_REASON

    def wait_for_retained_heartbeat(self, timeout_s: float = 1.5) -> dict | None:
        """Subscribe to this robot's own heartbeat topic; return a RETAINED payload, if any.

        A selftest-only probe (Codex round 3 follow-up, PR #214 P1, comment
        3927287968), NOT part of the `Publisher` ABC -- it's a `MqttPublisher`-
        specific capability, called via `getattr(publisher,
        "wait_for_retained_heartbeat", None)` from `selftest.run_selftest`
        (see its `_check_no_live_session`), so any `Publisher` implementation
        that doesn't offer it (including most test doubles) simply skips the
        check rather than needing to grow the ABC or stub out a method it has
        no use for. Design choice: keeping this as a small, direct-paho,
        selftest-scoped helper on `MqttPublisher` was cleaner than adding a
        new abstract method every `Publisher` implementation would have to
        carry, most of which (the live service's own usage) never need it.

        Subscribes at QoS 1, waits up to `timeout_s` for the FIRST message
        with its `retain` flag set (a broker delivers any existing retained
        message on that topic immediately upon subscribing -- before any
        live traffic), then unsubscribes and restores the client's prior
        `on_message` handler either way. A non-retained message (live
        traffic arriving in the same window) is ignored; it does not
        satisfy or extend the wait.

        Returns:
            The retained heartbeat's parsed JSON payload, or `None` if
            nothing retained arrived within `timeout_s` (a fresh
            robot/broker with nothing retained yet).

        Raises:
            PublishError: not connected, the broker did not grant the
                subscription (no SUBACK, or a SUBACK failure reason; fail
                closed, since a refused probe sees nothing), or a retained payload DID arrive
                but failed to parse as a JSON object -- garbage bytes or
                valid-but-non-object JSON (e.g. a bare array) on the
                robot's own heartbeat topic (Codex round 3 follow-up, PR
                #214 P2, comment 3927023413's sibling finding: fail CLOSED
                here rather than silently treating "couldn't tell" the same
                as "definitely safe, proceed" -- see
                `_parse_heartbeat_payload`). The message names the
                truncated raw payload.

        """
        client = self._client  # read once: connect() can clear it concurrently
        if client is None:
            raise PublishError("publisher is not connected")
        topic = wire_topic(self._tenant, self._robot, "heartbeat")
        result: dict[str, object] = {}
        done = threading.Event()

        def _on_retained_message(_client: object, _userdata: object, message: object) -> None:
            if done.is_set() or not message.retain:  # type: ignore[attr-defined]
                return
            try:
                result["payload"] = _parse_heartbeat_payload(message.payload)  # type: ignore[attr-defined]
            except PublishError as exc:
                result["error"] = exc
            done.set()

        previous_on_message = client.on_message
        client.on_message = _on_retained_message
        try:
            self._subscribe_acked((topic,), _paho().SubscribeOptions(qos=1, noLocal=True))
            done.wait(timeout=timeout_s)
        finally:
            client.unsubscribe(topic)
            client.on_message = previous_on_message
        if "error" in result:
            raise result["error"]  # type: ignore[misc]
        return result.get("payload")  # type: ignore[return-value]

    def watch_live_session(self) -> LiveSessionWatch:
        """Subscribe to this robot's heartbeat AND schema topics; keep watching both.

        Codex round 3 follow-up (PR #214, P1, comment 3927287968's own
        follow-up; widened by comment 3928569268): unlike
        `wait_for_retained_heartbeat` (a bounded one-shot probe that
        unsubscribes as soon as it returns), the returned `LiveSessionWatch`
        stays subscribed until its own `.stop()` is called, so `run_selftest`
        can keep polling `.detected` for the ENTIRE run -- catching a live
        service that RESUMES mid-run, not just one that was already
        connected at the moment this was called. See `LiveSessionWatch`'s
        own docstring for the full reasoning.

        Watches BOTH topics, not just heartbeat (comment 3928569268): a
        resuming `FleetService`'s heartbeat thread can block indefinitely in
        `spool.stats()` on the exclusive lock this selftest run holds, so it
        may NEVER emit the `online: true` beat a heartbeat-only watch
        depends on -- while its ROUTER (a separate, lock-free
        pending/reconnect path) reconnects and republishes the live schema
        regardless. Watching the schema topic too closes that gap
        independent of whatever lock a resuming service happens to be stuck
        behind: the schema publish itself IS the pollution.

        No payload parsing any more, on EITHER topic (comment 3928569268):
        this now watches for the pollution ACT ITSELF -- any message
        arriving at all -- rather than trying to decide from its content
        whether it's "dangerous". That simplification is only safe because
        of the two subscribe options below; without them it would false-
        abort constantly.

        Intended to be called right after `wait_for_retained_heartbeat` has
        already cleared the START state (see `selftest._check_no_live_session`)
        -- this method does not itself wait for or return the current
        retained state; it only arms the ongoing watch going forward.

        Subscribes both topics with TWO MQTT5 `SubscribeOptions`:

        - `noLocal=True` (critical, found only by the live-broker e2e suite
          -- `FakeFleetPaho`'s unit-test double doesn't simulate broker
          echo, so this was invisible to the mocked tests): without it, a
          broker delivers a client's OWN publishes back to itself on a
          topic it's subscribed to. `run_selftest` publishes its OWN schema
          and heartbeat over THIS SAME publisher during the run, on these
          exact topics -- with `noLocal=False` (the default), those
          publishes loop straight back through this watch's own
          `on_message` callback and get mistaken for a genuinely different,
          live session, aborting every single run. `noLocal=True` tells the
          broker to never deliver this client's own publishes back to it,
          so only an actual OTHER session's message can ever set
          `.detected`.
        - `retainHandling=2` (`RETAIN_DO_NOT_SEND`, comment 3928569268):
          a retained schema ALWAYS exists on a robot's schema topic once
          anything has ever run there (the live service's own pre-pause
          schema, if nothing else) -- the MQTT5 default (`retainHandling=0`,
          `RETAIN_SEND_ON_SUBSCRIBE`) would replay it the instant this
          subscribes, and since content is no longer parsed, that replay
          alone would false-abort every single run. `retainHandling=2`
          suppresses that replay entirely: only a message actually
          PUBLISHED after this subscribes can ever arrive, which is exactly
          what "a NEW publish from another session" means.

        Raises:
            PublishError: not connected, or the broker did not grant either
                subscription (no SUBACK, or a SUBACK failure reason). The
                watch is stopped before raising: an unarmed watch would
                never fire.

        """
        client = self._client  # read once: connect() can clear it concurrently
        if client is None:
            raise PublishError("publisher is not connected")
        heartbeat_topic = wire_topic(self._tenant, self._robot, "heartbeat")
        schema_topic = wire_topic(self._tenant, self._robot, "schema")
        watch = LiveSessionWatch(
            client=client,
            topics=(heartbeat_topic, schema_topic),
            previous_on_message=client.on_message,
        )

        def _on_message(_client: object, _userdata: object, _message: object) -> None:
            # Content-agnostic by design (comment 3928569268): `noLocal`
            # already rules out this session's own publishes, and
            # `retainHandling=2` already rules out the pre-existing
            # retained schema -- so ANY delivery that reaches here is, by
            # construction, a NEW publish from a genuinely different
            # session. There is nothing left to parse or decide.
            watch.detected.set()

        client.on_message = _on_message
        options = _paho().SubscribeOptions(qos=1, noLocal=True, retainHandling=2)
        try:
            self._subscribe_acked((heartbeat_topic, schema_topic), options)
        except PublishError:
            # An unarmed watch would never fire; fail closed and undo.
            watch.stop()
            raise
        return watch

    @_serialized
    def disconnect_without_publishing(self) -> None:
        """Tear down the connection WITHOUT publishing a clean-stop heartbeat.

        A selftest-only cleanup helper (Codex round 3 follow-up, PR #214
        P1, comment 3927287968), used when `run_selftest`'s live-session
        refusal (`wait_for_retained_heartbeat` found a connected live
        session) needs to release THIS session's deterministic client id
        before raising -- otherwise it lingers until this `MqttPublisher`
        is eventually garbage-collected, which is neither prompt nor
        reliable enough to guarantee a follow-up run can immediately
        reclaim the same client id cleanly.

        Deliberately NOT `close()`: a live session was just detected as
        connected, and even `close()`'s non-retained clean-stop beat (with
        `retain_messages=False`) would still deliver a misleading momentary
        `online: false` to whoever is watching THAT live session's own
        heartbeat topic -- exactly the class of problem this whole
        precondition exists to prevent. This tears the connection down
        silently: no publish of any kind.

        Idempotent and safe when never connected, same as `close()`.
        """
        client, self._client = self._client, None
        if client is None:
            return
        self._closing = True
        try:
            client.loop_stop()
            client.disconnect()
        finally:
            self._closing = False
            self._retire_client(client)

    @_serialized
    def close(self, reason: str = "stopped") -> None:
        """Publish a clean-stop heartbeat (best-effort) then stop and disconnect.

        Idempotent: safe to call more than once, and safe when never connected.

        Args:
            reason: Carried verbatim in the clean-stop heartbeat's `reason`
                field (spec §3). `FleetService.stop()` uses the default
                `"stopped"`; `FleetService.pause()` passes `"paused"` so a
                paused robot's last retained heartbeat reads distinctly from
                a genuinely stopped one. Retained only when
                `self._retain_messages` is `True` (the live service default)
                -- the selftest's clean-stop beat must not leave a retained
                `online: false` corpse on the shared robot's heartbeat
                topic (Codex round 3 follow-up, PR #214 P1 on comment
                3927023413), or the robot would look dead until its live
                service's next beat.

        """
        client, self._client = self._client, None
        if client is None:
            return
        self._closing = True
        try:
            if client.is_connected():
                stopped = {"v": 1, "t": time.time(), "online": False, "reason": reason}
                try:
                    info = client.publish(
                        wire_topic(self._tenant, self._robot, "heartbeat"),
                        _dump(stopped),
                        qos=1,
                        retain=self._retain_messages,
                    )
                    info.wait_for_publish(timeout=5.0)
                except Exception:
                    logging.debug("Clean-stop heartbeat publish failed; closing anyway")
            client.loop_stop()
            client.disconnect()
        finally:
            self._closing = False
            self._retire_client(client)
