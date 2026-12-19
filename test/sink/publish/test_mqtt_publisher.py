"""MqttPublisher unit tests over a fake paho client (no broker)."""

import collections
import gc
import importlib
import json
import sys
import threading
import types
import weakref

import pytest

from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import FleetDisabledError
from bagel_mcp.sink.publish import mqtt as publish_mqtt
from bagel_mcp.sink.publish.publisher import PublishError


class FakeMsgInfo:
    def __init__(
        self, rc: int = 0, published: bool = True, raise_on_wait: Exception | None = None
    ) -> None:
        self.rc = rc
        self.mid = 1
        self._published = published
        self._raise = raise_on_wait

    def wait_for_publish(self, timeout: float | None = None) -> None:
        if self._raise:
            raise self._raise

    def is_published(self) -> bool:
        return self._published


class FakeMqttMessage:
    """Minimal stand-in for paho's `MQTTMessage`: `topic`/`payload`/`retain`."""

    def __init__(self, topic: str, payload: bytes, retain: bool) -> None:
        self.topic = topic
        self.payload = payload
        self.retain = retain


class FakeFleetPaho:
    MQTT_ERR_SUCCESS = 0

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.calls: list[tuple[object, ...]] = []
        self.will: tuple[str, str, int, bool] | None = None
        self.tls: dict[str, object] | None = None
        self.userpass: tuple[str, str | None] | None = None
        self._connected = False
        self.next_info = FakeMsgInfo()
        # Codex round 3 follow-up (PR #214, P1, comment 3927287968):
        # subscribe/unsubscribe/on_message support for
        # `wait_for_retained_heartbeat`'s own unit tests. `queued_message`,
        # if set, is delivered synchronously (via `on_message`) the instant
        # `subscribe()` is called -- mirroring a real broker replaying a
        # retained message immediately upon subscribing, before any live
        # traffic.
        self.on_message: object = None
        self.subscribed_topics: list[str] = []
        self.subscribe_options: list[object] = []
        self.unsubscribed_topics: list[str] = []
        self.queued_message: FakeMqttMessage | None = None
        # PUBACK/SUBACK simulation: `puback_reason` is handed to
        # `on_publish` for every completed publish; `suback_reasons` (or
        # `None` to drop the SUBACK entirely) to `on_subscribe`.
        self.on_publish: object = None
        self.on_subscribe: object = None
        self.puback_reason: object = 0
        self.suback_reasons: list[int] | None = [1]
        self.subscribe_rc = 0
        self.subscribe_packets: list[list[str]] = []
        self.suback_reasons_override: list[int] | None = None
        self._mid = 0

    def will_set(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None:
        self.will = (topic, payload, qos, retain)

    def tls_set(self, **kwargs: object) -> None:
        self.tls = kwargs

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        self.userpass = (username, password)

    def connect(self, host: str, port: int, keepalive: int = 60) -> None:
        self.calls.append(("connect", host, port, keepalive))
        self._connected = True

    def loop_start(self) -> None:
        self.calls.append(("loop_start",))

    def loop_stop(self) -> None:
        self.calls.append(("loop_stop",))

    def disconnect(self) -> None:
        self.calls.append(("disconnect",))
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def publish(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> FakeMsgInfo:
        self.calls.append(("publish", topic, payload, qos, retain))
        self._mid += 1
        info = self.next_info
        info.mid = self._mid
        if info.rc == 0 and info.is_published() and self.on_publish is not None:
            self.on_publish(self, None, info.mid, self.puback_reason, None)
        return info

    def subscribe(self, topic: object, qos: int = 0, options: object = None) -> tuple[int, int]:
        pairs = topic if isinstance(topic, list) else [(topic, options)]
        self.subscribe_packets.append([name for name, _ in pairs])
        for name, opts in pairs:
            self.calls.append(("subscribe", name, qos, opts))
            self.subscribed_topics.append(name)
            self.subscribe_options.append(opts)
        self._mid += 1
        if self.subscribe_rc == 0 and self.suback_reasons is not None and self.on_subscribe:
            reasons = self.suback_reasons * len(pairs)
            if self.suback_reasons_override is not None:
                reasons = list(self.suback_reasons_override)
            self.on_subscribe(self, None, self._mid, reasons, None)
        if self.queued_message is not None and self.on_message is not None:
            self.on_message(self, None, self.queued_message)
        return self.subscribe_rc, self._mid

    def unsubscribe(self, topic: str) -> None:
        self.calls.append(("unsubscribe", topic))
        self.unsubscribed_topics.append(topic)


class FakeSubscribeOptions:
    """Minimal stand-in for paho's MQTT5 `SubscribeOptions` -- just enough to
    let `mqtt.py` construct one and this fake record what it asked for."""

    def __init__(
        self,
        qos: int = 0,
        noLocal: bool = False,  # noqa: N803
        retainHandling: int = 0,  # noqa: N803
        **_kw: object,
    ) -> None:
        self.qos = qos
        self.noLocal = noLocal
        self.retainHandling = retainHandling


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeFleetPaho]:
    holder: dict[str, FakeFleetPaho] = {}

    def fake_client(**kwargs: object) -> FakeFleetPaho:
        holder["client"] = FakeFleetPaho(**kwargs)
        return holder["client"]

    fake_module = types.SimpleNamespace(
        Client=fake_client,
        CallbackAPIVersion=types.SimpleNamespace(VERSION2="v2"),
        MQTTv5=5,
        MQTT_ERR_SUCCESS=0,
        SubscribeOptions=FakeSubscribeOptions,
    )
    monkeypatch.setattr(publish_mqtt, "_paho", lambda: fake_module)
    return holder


def _publisher(**kw: object) -> publish_mqtt.MqttPublisher:
    defaults = dict(broker_url="mqtts://fleet.example.com", tenant="acme", robot="r7")
    defaults.update(kw)
    return publish_mqtt.MqttPublisher(**defaults)


class TestConnect:
    def test_will_is_set_before_connect_with_lwt_payload(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher(tls_ca_certs="/ca.pem", tls_certfile="/c.pem", tls_keyfile="/k.pem")
        p.connect()
        client = fake["client"]
        topic, payload, qos, retain = client.will
        assert topic == "bagel/v1/acme/r7/heartbeat"
        assert json.loads(payload) == {"v": 1, "online": False, "reason": "lwt"}
        assert qos == 1 and retain is True
        # will_set recorded before connect in the call ordering
        # will/tls/userpass aren't in calls; connect is first *call*
        assert client.calls[0][0] == "connect"
        assert client.tls == {"ca_certs": "/ca.pem", "certfile": "/c.pem", "keyfile": "/k.pem"}

    def test_mqtts_defaults_to_8883_and_mqtt_to_1883(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher(broker_url="mqtts://h")
        p.connect()
        assert fake["client"].calls[0] == ("connect", "h", 8883, 30)
        p2 = _publisher(broker_url="mqtt://h2:1884")
        p2.connect()
        assert fake["client"].calls[0] == ("connect", "h2", 1884, 30)

    def test_bad_scheme_raises_at_construction(self) -> None:
        with pytest.raises(ValueError, match="scheme"):
            _publisher(broker_url="http://h")

    def test_plain_broker_sets_no_tls(self, fake: dict[str, FakeFleetPaho]) -> None:
        _publisher(broker_url="mqtt://h").connect()
        assert fake["client"].tls is None

    def test_client_id_is_deterministic(self, fake: dict[str, FakeFleetPaho]) -> None:
        _publisher().connect()
        assert fake["client"].kwargs["client_id"] == "bagel/acme/r7"

    def test_client_id_is_deterministic_across_reconnects(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        # Codex review: reconnect displacement semantics depend on the same
        # (tenant, robot) pair always producing the same client id.
        p = _publisher()
        p.connect()
        first_id = fake["client"].kwargs["client_id"]
        p.connect()
        second_id = fake["client"].kwargs["client_id"]
        assert first_id == second_id == "bagel/acme/r7"

    def test_client_id_does_not_collide_across_tenant_robot_boundary(
        self, fake: dict[str, FakeFleetPaho], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Codex review (3909409399): the old "bagel-{tenant}-{robot}" format
        # collided on the hyphen -- ("acme-west", "r7") and ("acme",
        # "west-r7") both produced "bagel-acme-west-r7". "/" is outside both
        # id charsets, so the new delimiter is provably collision-free.
        _publisher(tenant="acme-west", robot="r7").connect()
        id_a = fake["client"].kwargs["client_id"]

        _publisher(tenant="acme", robot="west-r7").connect()
        id_b = fake["client"].kwargs["client_id"]

        assert id_a != id_b
        assert id_a == "bagel/acme-west/r7"
        assert id_b == "bagel/acme/west-r7"

    def test_client_id_suffix_defaults_to_empty_unchanged_live_id(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """The live service's own publisher never passes `client_id_suffix`
        -- its id must stay exactly what it always was."""
        _publisher().connect()
        assert fake["client"].kwargs["client_id"] == "bagel/acme/r7"

    def test_client_id_suffix_is_appended(self, fake: dict[str, FakeFleetPaho]) -> None:
        """Codex round 3 follow-up (PR #214, P2, comment 3925391258): the
        selftest CLI passes `client_id_suffix="/selftest"` so its
        MqttPublisher never derives the SAME client id as the live
        service's own (same tenant/robot) -- a broker kicks the existing
        session when a new connection claims an already-connected client
        id, so without this the selftest would displace live streaming."""
        _publisher(client_id_suffix="/selftest").connect()
        assert fake["client"].kwargs["client_id"] == "bagel/acme/r7/selftest"

    def test_client_id_suffix_uses_a_provably_collision_free_delimiter(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Codex round 3 follow-up (PR #214, P2, comment 3927231074): a
        hyphen suffix ("-selftest") reintroduces exactly the
        hyphen-injectivity ambiguity the "/" delimiter between
        tenant/robot was already fixed for -- robot "r7" with a "-selftest"
        suffix and a robot actually NAMED "r7-selftest" would collide on
        the same client id. "/" is outside both id charsets (robot ids
        match ^[a-z0-9][a-z0-9_-]{0,62}$), so "/selftest" is provably
        collision-free the same way the tenant/robot delimiter is."""
        _publisher(tenant="acme", robot="r7").connect()
        id_a = fake["client"].kwargs["client_id"]

        _publisher(tenant="acme", robot="r7", client_id_suffix="/selftest").connect()
        id_b = fake["client"].kwargs["client_id"]

        _publisher(tenant="acme", robot="r7-selftest").connect()
        id_c = fake["client"].kwargs["client_id"]

        assert id_a == "bagel/acme/r7"
        assert id_b == "bagel/acme/r7/selftest"
        assert id_c == "bagel/acme/r7-selftest"
        assert len({id_a, id_b, id_c}) == 3  # no collision

    def test_client_id_suffix_is_deterministic_across_reconnects(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Same determinism guarantee as the unsuffixed id: a suffixed
        client id must still be identical on every reconnect, not merely
        different from the live service's."""
        p = _publisher(client_id_suffix="/selftest")
        p.connect()
        first_id = fake["client"].kwargs["client_id"]
        p.connect()
        second_id = fake["client"].kwargs["client_id"]
        assert first_id == second_id == "bagel/acme/r7/selftest"

    def test_connect_raises_when_fleet_disabled_before_touching_paho(
        self, fake: dict[str, FakeFleetPaho], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "FLEET_ENABLED", False)
        p = _publisher()
        with pytest.raises(FleetDisabledError, match="FLEET_ENABLED"):
            p.connect()
        assert fake == {}

    def test_reconnect_tears_down_prior_client_before_replacing_it(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        first = fake["client"]
        p.connect()
        second = fake["client"]
        assert first is not second
        assert ("loop_stop",) in first.calls and ("disconnect",) in first.calls
        assert not first.is_connected()
        assert second.is_connected()
        assert p.connected


class TestPublish:
    def test_publishes_json_qos1_on_wire_topic(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        p.publish_channels({"v": 1, "seq": 3})
        call = next(c for c in fake["client"].calls if c[0] == "publish")
        assert call[1] == "bagel/v1/acme/r7/channels"
        assert json.loads(call[2]) == {"v": 1, "seq": 3}
        assert call[3] == 1 and call[4] is False

    def test_retained_kinds(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        p.publish_schema({"v": 1, "channels": []})
        call = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert call[1].endswith("/schema") and call[4] is True

    def test_unacked_publish_raises(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].next_info = FakeMsgInfo(published=False)
        with pytest.raises(PublishError):
            p.publish_event({"v": 1})

    def test_bad_rc_raises(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].next_info = FakeMsgInfo(rc=4)
        with pytest.raises(PublishError):
            p.publish_channels({"v": 1})

    def test_wait_timeout_wraps_into_publish_error(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].next_info = FakeMsgInfo(raise_on_wait=RuntimeError("timed out"))
        with pytest.raises(PublishError, match="timed out|not acknowledged"):
            p.publish_channels({"v": 1})


class TestBrokerAcks:
    """PR #326 review: a broker's MQTT 5 failure reason codes must not read as success."""

    def test_puback_failure_reason_raises(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].puback_reason = 0x87  # Not authorized
        with pytest.raises(PublishError, match="rejected"):
            p.publish_channels({"v": 1})

    def test_puback_success_reason_with_no_matching_data_still_succeeds(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        fake["client"].puback_reason = 0x10  # No matching subscribers: still success
        p.publish_channels({"v": 1})

    def test_puback_failure_with_real_paho_reason_code(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        reasoncodes = pytest.importorskip("paho.mqtt.reasoncodes")
        packettypes = pytest.importorskip("paho.mqtt.packettypes")
        p = _publisher()
        p.connect()
        fake["client"].puback_reason = reasoncodes.ReasonCode(
            packettypes.PacketTypes.PUBACK, identifier=0x87
        )
        with pytest.raises(PublishError, match="rejected"):
            p.publish_event({"v": 1})

    def test_retained_probe_suback_failure_fails_closed(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        prior = object()
        client.on_message = prior
        client.suback_reasons = [0x87]
        with pytest.raises(PublishError, match="refused subscription"):
            p.wait_for_retained_heartbeat(timeout_s=0.05)
        assert client.unsubscribed_topics == ["bagel/v1/acme/r7/heartbeat"]
        assert client.on_message is prior

    def test_retained_probe_missing_suback_fails_closed(
        self, fake: dict[str, FakeFleetPaho], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(publish_mqtt, "_SUBACK_TIMEOUT_S", 0.05)
        p = _publisher()
        p.connect()
        fake["client"].suback_reasons = None
        with pytest.raises(PublishError, match="no SUBACK"):
            p.wait_for_retained_heartbeat(timeout_s=0.05)

    def test_retained_probe_local_subscribe_error_fails_closed(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        fake["client"].subscribe_rc = 4
        with pytest.raises(PublishError, match="subscribe failed"):
            p.wait_for_retained_heartbeat(timeout_s=0.05)

    def test_watch_suback_failure_raises_and_stops_watch(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        prior = object()
        client.on_message = prior
        client.suback_reasons = [0x87]
        with pytest.raises(PublishError, match="refused subscription"):
            p.watch_live_session()
        assert client.on_message is prior
        assert client.unsubscribed_topics == [
            "bagel/v1/acme/r7/heartbeat",
            "bagel/v1/acme/r7/schema",
        ]

    def test_watch_subscribes_both_topics_in_one_packet(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """No round-trip gap between the heartbeat and schema subscriptions."""
        p = _publisher()
        p.connect()
        p.watch_live_session()
        assert fake["client"].subscribe_packets == [
            ["bagel/v1/acme/r7/heartbeat", "bagel/v1/acme/r7/schema"]
        ]

    def test_watch_partial_suback_refusal_raises(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].suback_reasons_override = [1, 0x87]
        with pytest.raises(PublishError, match="refused subscription"):
            p.watch_live_session()

    def test_watch_short_suback_reason_list_raises(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].suback_reasons_override = [1]
        with pytest.raises(PublishError, match="refused subscription"):
            p.watch_live_session()

    def test_late_suback_for_abandoned_mid_is_dropped(
        self, fake: dict[str, FakeFleetPaho], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(publish_mqtt, "_SUBACK_TIMEOUT_S", 0.05)
        p = _publisher()
        p.connect()
        client = fake["client"]
        client.suback_reasons = None
        with pytest.raises(PublishError, match="no SUBACK"):
            p.wait_for_retained_heartbeat(timeout_s=0.05)
        abandoned_mid = client._mid
        p._on_subscribe(client, None, abandoned_mid, [1], None)
        assert abandoned_mid not in p._acks[client].suback

    def test_reconnect_mid_publish_does_not_lose_a_puback_rejection(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Ack state is per client: a connect() that replaces the client after
        the old PUBACK callback ran must not turn a rejection into success."""
        p = _publisher()
        p.connect()
        old_client = fake["client"]
        old_client.puback_reason = 0x87

        class _ReconnectingInfo(FakeMsgInfo):
            def wait_for_publish(self, timeout: float | None = None) -> None:
                p.connect()  # e.g. a router reconnect on another thread

        old_client.next_info = _ReconnectingInfo()
        with pytest.raises(PublishError, match="rejected"):
            p.publish_channels({"v": 1})
        assert fake["client"] is not old_client

    def test_reused_mid_keeps_each_publishs_own_puback_reason(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """A stalled reader must still get its own reason when the 16-bit mid
        was reused (and acked) by a later publish before it looked."""
        p = _publisher()
        p.connect()
        client = fake["client"]
        p._on_publish(client, None, 7, 0x87, None)  # stalled publish A: rejected
        p._on_publish(client, None, 7, 0, None)  # later publish B, same mid: ok
        published = FakeMsgInfo()
        published.mid = 7
        assert p._take_puback(p._acks[client], published) == 0x87
        assert p._take_puback(p._acks[client], published) == 0
        assert p._acks[client].puback == {}

    def test_disconnected_publish_raises_publish_error_not_runtime_error(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """paho's is_published() raises RuntimeError after a local publish
        failure; that must stay a PublishError the router can retry on."""

        class _DisconnectedInfo(FakeMsgInfo):
            def is_published(self) -> bool:
                raise RuntimeError("Message publish failed: The client is not currently connected.")

        p = _publisher()
        p.connect()
        client = fake["client"]
        client.next_info = _DisconnectedInfo(
            rc=4, raise_on_wait=RuntimeError("Message publish failed: not connected")
        )
        with pytest.raises(PublishError, match="not acknowledged"):
            p.publish_channels({"v": 1})
        # NO_CONN (rc 4): paho keeps and later resends the message, so its
        # late PUBACK is expected and must be dropped when it comes.
        assert client.next_info.mid in p._acks[client].puback_abandoned
        client.next_info = _DisconnectedInfo(rc=4)
        with pytest.raises(PublishError, match="publish failed"):
            p.publish_channels({"v": 1})

    def test_puback_is_matched_to_its_own_message_across_a_mid_wrap(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Reasons are tagged with paho's message info: a later publish that
        reused the mid and reads first must not take the stalled one's reason."""
        p = _publisher()
        p.connect()
        client = fake["client"]
        stalled, later = FakeMsgInfo(), FakeMsgInfo()
        stalled.mid = later.mid = 9
        client._out_messages = {9: types.SimpleNamespace(info=stalled)}
        p._on_publish(client, None, 9, 0x87, None)  # stalled publish: rejected
        client._out_messages = {9: types.SimpleNamespace(info=later)}
        p._on_publish(client, None, 9, 0, None)  # later publish, same mid: ok
        acks = p._acks[client]
        assert p._take_puback(acks, later) == 0  # reads first, gets its own
        assert p._take_puback(acks, stalled) == 0x87
        assert acks.puback == {}

    def test_parked_mid_is_not_poisoned_by_a_local_failure(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        client.next_info = FakeMsgInfo(rc=15, published=False)  # MQTT_ERR_QUEUE_SIZE
        with pytest.raises(PublishError, match="publish failed"):
            p.publish_channels({"v": 1})
        failed_mid = client.next_info.mid
        assert failed_mid not in p._acks[client].puback_abandoned
        # A later publish that reuses this mid still gets its PUBACK.
        p._on_publish(client, None, failed_mid, 0, None)
        assert failed_mid in p._acks[client].puback

    def test_no_conn_publishes_are_cleaned_up_when_resent_after_reconnect(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Every publish attempted during an outage (MQTT_ERR_NO_CONN) is
        resent by paho after the reconnect; each late PUBACK must be dropped,
        never left in acks.puback."""
        p = _publisher()
        p.connect()
        client = fake["client"]
        mids = []
        for _ in range(3):
            client.next_info = FakeMsgInfo(rc=4, published=False)
            with pytest.raises(PublishError):
                p.publish_channels({"v": 1})
            mids.append(client.next_info.mid)
        acks = p._acks[client]
        assert set(mids) <= acks.puback_abandoned
        for mid in mids:  # paho resends after reconnecting; PUBACKs arrive
            p._on_publish(client, None, mid, 0, None)
        assert acks.puback == {}
        assert not (set(mids) & acks.puback_abandoned)

    def test_late_puback_after_a_timeout_is_dropped(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        client.next_info = FakeMsgInfo(published=False, raise_on_wait=TimeoutError("slow"))
        with pytest.raises(PublishError, match="not acknowledged"):
            p.publish_channels({"v": 1})
        mid = client.next_info.mid
        assert mid in p._acks[client].puback_abandoned
        p._on_publish(client, None, mid, 0x87, None)  # the late PUBACK
        assert p._acks[client].puback == {}
        assert mid not in p._acks[client].puback_abandoned

    def test_stale_suback_for_a_reused_mid_is_ignored(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        next_mid = client._mid + 1
        p._acks[client].suback[next_mid] = collections.deque([[0x87]])  # old answer
        assert p.wait_for_retained_heartbeat(timeout_s=0.05) is None
        assert next_mid not in p._acks[client].suback

    def test_missing_puback_reason_fails_closed(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].on_publish = None  # no reason recorded for the mid
        with pytest.raises(PublishError, match="no PUBACK reason"):
            p.publish_event({"v": 1})

    def test_timed_out_publish_does_not_leave_its_reason_behind(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        client.next_info = FakeMsgInfo(rc=4)
        with pytest.raises(PublishError):
            p.publish_channels({"v": 1})
        assert p._acks[client].puback == {}


class TestClose:
    def test_close_publishes_stopped_heartbeat_then_disconnects(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        p.close()
        client = fake["client"]
        stop = [c for c in client.calls if c[0] == "publish"][-1]
        body = json.loads(stop[2])
        assert body["online"] is False and body["reason"] == "stopped" and body["v"] == 1
        assert "t" in body
        assert ("loop_stop",) in client.calls and ("disconnect",) in client.calls
        # ordering: stopped-heartbeat publish before disconnect
        assert client.calls.index(stop) < client.calls.index(("disconnect",))

    def test_close_is_idempotent_and_safe_unconnected(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.close()
        p.close()

    def test_close_swallows_publish_failure(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].next_info = FakeMsgInfo(published=False)
        p.close()  # must not raise

    @pytest.mark.parametrize("reason", ["stopped", "paused"])
    def test_close_reason_flows_into_clean_stop_payload(
        self, fake: dict[str, FakeFleetPaho], reason: str
    ) -> None:
        p = _publisher()
        p.connect()
        p.close(reason=reason)
        stop = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert json.loads(stop[2])["reason"] == reason


class TestClientLifetime:
    """The finalizer holds the paho client; the client must not hold the publisher."""

    @pytest.mark.parametrize("teardown", ["close", "disconnect_without_publishing"])
    def test_torn_down_publisher_and_client_are_collectable(
        self, fake: dict[str, FakeFleetPaho], teardown: str
    ) -> None:
        p = _publisher()
        p.connect()
        getattr(p, teardown)()
        publisher_ref, client_ref = weakref.ref(p), weakref.ref(fake.pop("client"))
        del p
        gc.collect()
        assert publisher_ref() is None
        assert client_ref() is None

    def test_abandoned_publisher_is_collected_and_its_client_torn_down(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        publisher_ref = weakref.ref(p)
        del p
        gc.collect()
        assert publisher_ref() is None
        assert ("loop_stop",) in client.calls and ("disconnect",) in client.calls

    def test_replaced_client_is_released(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        first_ref = weakref.ref(fake["client"])
        p.connect()
        gc.collect()
        assert first_ref() is None
        assert p.connected

    def test_failed_reconnect_leaves_no_dead_client(
        self, fake: dict[str, FakeFleetPaho], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p = _publisher()
        p.connect()

        def _refuse(*_a: object, **_k: object) -> None:
            raise ConnectionRefusedError("broker down")

        monkeypatch.setattr(FakeFleetPaho, "connect", _refuse)
        with pytest.raises(ConnectionRefusedError):
            p.connect()
        with pytest.raises(PublishError, match="not connected"):
            p.publish_channels({"v": 1})

    def test_retiring_an_old_client_keeps_the_replacement_finalizer(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """close() can finish retiring its client after an overlapping
        connect() registered the replacement's finalizer."""
        p = _publisher()
        p.connect()
        old = p._client
        p._client = None  # close() has taken the old client ...
        p.connect()  # ... and a reconnect installs a new one meanwhile
        new = fake["client"]
        p._retire_client(old)  # close() now finishes its teardown
        registered = p._finalizer.peek()
        assert registered is not None and registered[2][0] is new
        del registered  # peek() also holds the publisher
        publisher_ref = weakref.ref(p)
        del p
        gc.collect()
        assert publisher_ref() is None
        assert ("loop_stop",) in new.calls  # the replacement was still torn down

    def test_connect_waits_for_an_in_progress_close(self, fake: dict[str, FakeFleetPaho]) -> None:
        """connect() and close() each swap the client and its finalizer, so a
        reconnect must not interleave with a close blocked on its stop beat."""
        p = _publisher()
        p.connect()
        old = fake["client"]
        in_close, release = threading.Event(), threading.Event()

        class _BlockingInfo(FakeMsgInfo):
            def wait_for_publish(self, timeout: float | None = None) -> None:
                in_close.set()
                release.wait(5)

        old.next_info = _BlockingInfo()
        closer = threading.Thread(target=p.close)
        closer.start()
        assert in_close.wait(5)
        connector = threading.Thread(target=p.connect)
        connector.start()
        connector.join(0.3)
        assert connector.is_alive()  # blocked behind close()
        release.set()
        closer.join(5)
        connector.join(5)
        new = fake["client"]
        assert new is not old and p._client is new
        registered = p._finalizer.peek()
        assert registered is not None and registered[2][0] is new
        del registered

    def test_connected_reads_the_client_once(self, fake: dict[str, FakeFleetPaho]) -> None:
        """connect() clears _client before building the replacement; a status
        read racing it must see either the client or None, never both."""

        class _Racing(publish_mqtt.MqttPublisher):
            reads = 0

            @property
            def _client(self) -> object:
                type(self).reads += 1
                return fake["client"] if type(self).reads == 1 else None

            @_client.setter
            def _client(self, _value: object) -> None:
                pass

        p = _Racing(broker_url="mqtts://fleet.example.com", tenant="acme", robot="r7")
        fake["client"] = FakeFleetPaho()
        fake["client"]._connected = True
        assert p.connected is True

    def test_callbacks_still_reach_the_live_publisher(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        fake["client"].on_disconnect(fake["client"], None, None, 0, None)
        assert p.reconnects == 1


class TestWaitForRetainedHeartbeat:
    """Codex round 3 follow-up (PR #214, P1, comment 3927287968): the
    selftest-only probe `run_selftest` uses (via `_check_no_live_session`)
    to detect a live session before publishing anything.
    """

    def test_retained_message_is_returned(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        client.queued_message = FakeMqttMessage(
            topic="bagel/v1/acme/r7/heartbeat",
            payload=json.dumps({"v": 1, "online": True}).encode(),
            retain=True,
        )

        result = p.wait_for_retained_heartbeat(timeout_s=0.05)

        assert result == {"v": 1, "online": True}
        assert client.subscribed_topics == ["bagel/v1/acme/r7/heartbeat"]
        assert client.unsubscribed_topics == ["bagel/v1/acme/r7/heartbeat"]

    def test_non_retained_message_is_ignored(self, fake: dict[str, FakeFleetPaho]) -> None:
        """A message arriving during the probe window without its `retain`
        flag set (live traffic, not a replayed retained message) must not
        satisfy the wait."""
        p = _publisher()
        p.connect()
        fake["client"].queued_message = FakeMqttMessage(
            topic="bagel/v1/acme/r7/heartbeat",
            payload=json.dumps({"v": 1, "online": True}).encode(),
            retain=False,
        )

        result = p.wait_for_retained_heartbeat(timeout_s=0.05)

        assert result is None

    def test_garbage_bytes_fail_closed(self, fake: dict[str, FakeFleetPaho]) -> None:
        """Codex round 3 follow-up (PR #214, P2, comment 3927023413's
        sibling finding): a retained payload that isn't even valid UTF-8/
        JSON must never be silently treated the same as "nothing retained,
        proceed" -- something IS on the topic and this process cannot tell
        what it means, so the safe default is to refuse."""
        p = _publisher()
        p.connect()
        fake["client"].queued_message = FakeMqttMessage(
            topic="bagel/v1/acme/r7/heartbeat",
            payload=b"\xff\xfe not valid utf-8 or json",
            retain=True,
        )

        with pytest.raises(PublishError, match="heartbeat"):
            p.wait_for_retained_heartbeat(timeout_s=0.05)

        # Still tears itself down cleanly even on the fail-closed path.
        assert fake["client"].unsubscribed_topics == ["bagel/v1/acme/r7/heartbeat"]

    def test_non_object_json_fails_closed(self, fake: dict[str, FakeFleetPaho]) -> None:
        """Valid JSON that isn't a mapping (e.g. a bare array) is just as
        unusable as garbage bytes -- `.get("online")` would either crash or
        (worse) silently misbehave; refuse instead of guessing."""
        p = _publisher()
        p.connect()
        fake["client"].queued_message = FakeMqttMessage(
            topic="bagel/v1/acme/r7/heartbeat",
            payload=json.dumps([1, 2, 3]).encode(),
            retain=True,
        )

        with pytest.raises(PublishError, match="heartbeat"):
            p.wait_for_retained_heartbeat(timeout_s=0.05)

    def test_no_message_returns_none_within_timeout(self, fake: dict[str, FakeFleetPaho]) -> None:
        """A fresh robot/broker with nothing retained: times out, returns
        `None` (not an error -- `None` means "proceed" to the caller)."""
        p = _publisher()
        p.connect()

        result = p.wait_for_retained_heartbeat(timeout_s=0.05)

        assert result is None

    def test_unsubscribes_and_restores_prior_handler_even_on_timeout(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]

        def _prior_handler(*_args: object) -> None:
            pass

        client.on_message = _prior_handler

        p.wait_for_retained_heartbeat(timeout_s=0.05)

        assert client.unsubscribed_topics == ["bagel/v1/acme/r7/heartbeat"]
        assert client.on_message is _prior_handler

    def test_raises_when_not_connected(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        with pytest.raises(PublishError):
            p.wait_for_retained_heartbeat()


class TestWatchLiveSession:
    """Codex round 3 follow-up (PR #214, P1, comment 3927287968; widened by
    comment 3928569268): unlike `wait_for_retained_heartbeat` (a bounded,
    one-shot, START-only probe), `watch_live_session()` keeps BOTH the
    heartbeat topic AND the schema topic subscribed so ANY message arriving
    on either, ANY time later, sets `.detected` -- watching for the
    pollution act itself (a schema/heartbeat publish reaching a real
    subscriber), independent of whatever internal lock a resuming
    `FleetService`'s heartbeat thread might be stuck behind.

    Comment 3928569268: a resuming service's heartbeat thread can block
    indefinitely in `spool.stats()` on the exclusive lock this selftest
    run holds, so it may NEVER emit the `online: true` beat the OLD
    (heartbeat-only, content-parsing) watch depended on -- while its
    ROUTER (a separate, lock-free pending/reconnect path) reconnects and
    publishes the live schema regardless. Watching the schema topic too,
    content-agnostically (no more `online: true` parsing -- ANY delivery
    counts), closes that gap: the schema publish itself IS the pollution,
    so its mere arrival is sufficient, and simpler to reason about than
    trying to parse yet another topic's payload shape.
    """

    def test_subscribes_to_heartbeat_and_schema_topics_and_does_not_block(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()

        watch = p.watch_live_session()

        assert fake["client"].subscribed_topics == [
            "bagel/v1/acme/r7/heartbeat",
            "bagel/v1/acme/r7/schema",
        ]
        assert not watch.detected.is_set()

    def test_subscribes_with_no_local_so_this_clients_own_publishes_are_not_echoed(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Critical: without MQTT5's `noLocal` subscribe option, a broker
        delivers a client's OWN publishes back to itself on a topic it's
        subscribed to -- so `run_selftest`'s own, perfectly healthy schema
        and heartbeat publishes would loop back through this exact watch
        and be mistaken for a DIFFERENT, live session appearing mid-run.
        Caught only by the live-broker e2e suite (`FakeFleetPaho` doesn't
        simulate broker echo), traced back to this missing option."""
        p = _publisher()
        p.connect()

        p.watch_live_session()

        options_by_topic = dict(
            zip(fake["client"].subscribed_topics, fake["client"].subscribe_options, strict=True)
        )
        assert options_by_topic["bagel/v1/acme/r7/heartbeat"].noLocal is True
        assert options_by_topic["bagel/v1/acme/r7/schema"].noLocal is True

    def test_subscribes_with_retain_handling_do_not_send(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Codex round 3 follow-up, comment 3928569268: a retained schema
        ALWAYS exists on a robot's schema topic once anything has ever run
        there (the live service's own pre-pause schema, if nothing else)
        -- MQTT5's default `retainHandling` (`RETAIN_SEND_ON_SUBSCRIBE`, 0)
        would replay it the instant this subscribes, and a content-
        agnostic "ANY delivery = abort" watch would then false-abort every
        single run, instantly, even with no other session anywhere near
        the robot. `retainHandling=2` (`RETAIN_DO_NOT_SEND`) suppresses
        that replay entirely: only a message actually PUBLISHED after this
        subscribes can ever arrive, which is exactly what "a NEW publish
        from another session" means."""
        p = _publisher()
        p.connect()

        p.watch_live_session()

        options_by_topic = dict(
            zip(fake["client"].subscribed_topics, fake["client"].subscribe_options, strict=True)
        )
        assert options_by_topic["bagel/v1/acme/r7/heartbeat"].retainHandling == 2
        assert options_by_topic["bagel/v1/acme/r7/schema"].retainHandling == 2

    def test_a_later_heartbeat_message_sets_detected_regardless_of_content(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """A message arriving well AFTER `watch_live_session()` returns --
        simulating a live service that resumes mid-selftest-run -- must
        still be caught. No content parsing any more (comment 3928569268):
        the mere fact that ANOTHER session (noLocal already ruled out
        ourselves) is publishing on this robot's own heartbeat topic at
        all is the signal, regardless of what it says."""
        p = _publisher()
        p.connect()
        client = fake["client"]

        watch = p.watch_live_session()
        assert not watch.detected.is_set()

        client.on_message(
            client,
            None,
            FakeMqttMessage(
                topic="bagel/v1/acme/r7/heartbeat",
                payload=json.dumps({"v": 1, "online": False, "reason": "paused"}).encode(),
                retain=False,
            ),
        )

        assert watch.detected.is_set()

    def test_a_later_schema_message_sets_detected(self, fake: dict[str, FakeFleetPaho]) -> None:
        """The round-11 fix itself (comment 3928569268): a resuming
        service's heartbeat thread can be stuck behind the selftest's own
        `spool.exclusive()` lock (blocked in `spool.stats()`) and never
        emit the beat the old, heartbeat-only watch depended on -- while
        its lock-free ROUTER reconnects and republishes the live schema
        regardless. This is the schema-topic message that OLD watch could
        never see; the new one must abort on it."""
        p = _publisher()
        p.connect()
        client = fake["client"]

        watch = p.watch_live_session()
        assert not watch.detected.is_set()

        client.on_message(
            client,
            None,
            FakeMqttMessage(
                topic="bagel/v1/acme/r7/schema",
                payload=json.dumps({"v": 1, "channels": []}).encode(),
                retain=False,
            ),
        )

        assert watch.detected.is_set()

    def test_a_garbage_payload_still_sets_detected(self, fake: dict[str, FakeFleetPaho]) -> None:
        """No parsing happens at all any more -- mere arrival is the
        signal, so even a payload that wouldn't parse still counts."""
        p = _publisher()
        p.connect()
        client = fake["client"]

        watch = p.watch_live_session()
        client.on_message(
            client,
            None,
            FakeMqttMessage(
                topic="bagel/v1/acme/r7/schema",
                payload=b"\xff\xfe garbage",
                retain=False,
            ),
        )

        assert watch.detected.is_set()

    def test_stop_unsubscribes_both_topics_and_restores_prior_handler(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]

        def _prior_handler(*_args: object) -> None:
            pass

        client.on_message = _prior_handler
        watch = p.watch_live_session()
        assert client.on_message is not _prior_handler

        watch.stop()

        assert client.unsubscribed_topics == [
            "bagel/v1/acme/r7/heartbeat",
            "bagel/v1/acme/r7/schema",
        ]
        assert client.on_message is _prior_handler

    def test_stop_is_idempotent(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]

        watch = p.watch_live_session()
        watch.stop()
        watch.stop()  # must not raise, must not double-unsubscribe

        assert client.unsubscribed_topics == [
            "bagel/v1/acme/r7/heartbeat",
            "bagel/v1/acme/r7/schema",
        ]

    def test_raises_when_not_connected(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        with pytest.raises(PublishError):
            p.watch_live_session()


class TestDisconnectWithoutPublishing:
    """Codex round 3 follow-up (PR #214, P1, comment 3927287968): the
    silent-teardown helper `_check_no_live_session` uses on refusal --
    releases this session's deterministic client id promptly, WITHOUT
    publishing a clean-stop beat that could itself mislead a live watcher.
    """

    def test_tears_down_without_publishing_anything(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]

        p.disconnect_without_publishing()

        assert ("loop_stop",) in client.calls
        assert ("disconnect",) in client.calls
        assert not any(c[0] == "publish" for c in client.calls)
        assert p.connected is False

    def test_idempotent_and_safe_when_never_connected(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.disconnect_without_publishing()  # must not raise
        p.disconnect_without_publishing()  # a second call must not raise either


class TestRetainMessages:
    """Codex round 3 follow-up (PR #214, P1, comment 3927023413):
    `retain_messages=False` (the selftest) must leave no retained residue
    on the SAME shared robot topics the live service publishes to -- its
    fixture schema staying retained would make a late subscriber decode
    live batches against the wrong schema until the live service's next
    reconnect, and its close() beat leaving a retained `online: false`
    would make the robot look dead until the next live beat.
    """

    def test_selftest_publisher_forces_schema_unretained(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher(retain_messages=False)
        p.connect()
        p.publish_schema({"v": 1, "channels": []})
        call = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert call[1].endswith("/schema")
        assert call[4] is False  # retain

    def test_selftest_publisher_forces_heartbeat_unretained(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher(retain_messages=False)
        p.connect()
        p.publish_heartbeat({"v": 1, "online": True})
        call = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert call[1].endswith("/heartbeat")
        assert call[4] is False  # retain

    def test_selftest_publisher_forces_close_beat_unretained(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher(retain_messages=False)
        p.connect()
        p.close()
        stop = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert json.loads(stop[2])["online"] is False
        assert stop[4] is False  # retain

    def test_selftest_publisher_arms_no_last_will(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher(retain_messages=False)
        p.connect()
        assert fake["client"].will is None

    def test_live_default_publisher_schema_still_retained(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        """Re-pin (retain_messages defaults to True, unchanged for the live
        service): a retained schema is load-bearing there -- a late
        subscriber must be able to decode live batches without waiting."""
        p = _publisher()
        p.connect()
        p.publish_schema({"v": 1, "channels": []})
        call = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert call[1].endswith("/schema")
        assert call[4] is True  # retain

    def test_live_default_publisher_heartbeat_still_retained(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        p.publish_heartbeat({"v": 1, "online": True})
        call = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert call[1].endswith("/heartbeat")
        assert call[4] is True  # retain

    def test_live_default_publisher_close_beat_still_retained(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        p.close()
        stop = [c for c in fake["client"].calls if c[0] == "publish"][-1]
        assert stop[4] is True  # retain

    def test_live_default_publisher_still_arms_a_retained_last_will(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        _topic, _payload, _qos, retain = fake["client"].will
        assert retain is True


class TestSetTls:
    """CRITICAL fix: a post-renewal reconnect must pick up the NEW cert/key paths.

    `MqttPublisher` captures `tls_certfile`/`tls_keyfile` at construction and
    re-reads them from `self._tls` on every `connect()`. Without a seam to
    replace that dict after a renewal rotates the files on disk, every
    reconnect after the old files are unlinked fails forever. `set_tls`
    fixes this by atomically swapping in a NEW dict (never mutating the old
    one in place, so a router thread reading `self._tls` mid-connect never
    sees a half-updated mix of old and new paths).
    """

    def test_set_tls_replaces_the_tls_dict_with_a_new_object(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher(
            tls_ca_certs="/old-ca.pem", tls_certfile="/old-c.pem", tls_keyfile="/old-k.pem"
        )
        old_tls = p._tls

        p.set_tls(tls_ca_certs="/new-ca.pem", tls_certfile="/new-c.pem", tls_keyfile="/new-k.pem")

        assert p._tls is not old_tls  # a NEW dict, not an in-place mutation
        assert p._tls == {
            "ca_certs": "/new-ca.pem",
            "certfile": "/new-c.pem",
            "keyfile": "/new-k.pem",
        }
        # the old dict object itself is untouched -- a reader still holding
        # it (e.g. mid-connect on another thread) never sees a partial update
        assert old_tls == {
            "ca_certs": "/old-ca.pem",
            "certfile": "/old-c.pem",
            "keyfile": "/old-k.pem",
        }

    def test_reconnect_after_set_tls_uses_the_new_paths(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher(
            tls_ca_certs="/old-ca.pem", tls_certfile="/old-c.pem", tls_keyfile="/old-k.pem"
        )
        p.connect()
        assert fake["client"].tls == {
            "ca_certs": "/old-ca.pem",
            "certfile": "/old-c.pem",
            "keyfile": "/old-k.pem",
        }

        p.set_tls(tls_ca_certs="/new-ca.pem", tls_certfile="/new-c.pem", tls_keyfile="/new-k.pem")
        p.connect()  # forced reconnect, e.g. after a broker drop

        assert fake["client"].tls == {
            "ca_certs": "/new-ca.pem",
            "certfile": "/new-c.pem",
            "keyfile": "/new-k.pem",
        }


class TestReconnectCounter:
    def test_on_disconnect_is_registered_at_connect(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        assert fake["client"].on_disconnect is not None

    def test_disconnect_callback_increments_reconnects(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        assert p.reconnects == 0
        client = fake["client"]
        # Simulate paho VERSION2 firing the callback (client, userdata, flags, rc, props).
        client.on_disconnect(client, None, object(), object(), None)
        assert p.reconnects == 1
        client.on_disconnect(client, None, object(), object(), None)
        assert p.reconnects == 2

    def test_clean_close_does_not_double_count_as_reconnect(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        # close() drives the fake client to a disconnected state; since our fake
        # doesn't synchronously invoke on_disconnect (paho's real client does,
        # once the network thread is stopped), simulate that here.
        client = fake["client"]

        def fake_disconnect() -> None:
            client.calls.append(("disconnect",))
            client._connected = False
            client.on_disconnect(client, None, object(), object(), None)

        client.disconnect = fake_disconnect  # type: ignore[method-assign]
        p.close()
        assert p.reconnects == 0

    def test_replace_path_teardown_does_not_count_as_reconnect(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        first = fake["client"]

        # Simulate paho's "socket still live" semantics: when the prior
        # client's TCP session is still up (e.g. we are replacing it after a
        # wait_for_publish timeout, not a broker-side drop), disconnect()
        # fires on_disconnect synchronously -- same as the clean-close case
        # above. connect()'s replace-path teardown must gate this the same
        # way close() does.
        def fake_disconnect() -> None:
            first.calls.append(("disconnect",))
            first._connected = False
            first.on_disconnect(first, None, object(), object(), None)

        first.disconnect = fake_disconnect  # type: ignore[method-assign]
        p.connect()  # replace-path: tears down `first` before building the new client

        assert p.reconnects == 0

    def test_genuine_drop_outside_our_own_teardown_still_counts(
        self, fake: dict[str, FakeFleetPaho]
    ) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]
        # An ordinary broker-drop callback -- not fired from within our own
        # connect()/close() teardown -- must still be counted; the _closing
        # gate must not swallow this too.
        client.on_disconnect(client, None, object(), object(), None)
        assert p.reconnects == 1

    def test_handler_exceptions_are_swallowed(self, fake: dict[str, FakeFleetPaho]) -> None:
        p = _publisher()
        p.connect()
        client = fake["client"]

        class Boom:
            def __add__(self, other: object) -> "Boom":
                raise RuntimeError("boom")

        p.reconnects = Boom()  # force the increment inside the handler to raise
        client.on_disconnect(client, None, object(), object(), None)  # must not raise


def test_mqtt_module_does_not_import_paho_eagerly(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [m for m in sys.modules if m == "paho" or m.startswith("paho.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delitem(sys.modules, "bagel_mcp.sink.publish.mqtt", raising=False)
    importlib.import_module("bagel_mcp.sink.publish.mqtt")
    assert not any(m == "paho" or m.startswith("paho.") for m in sys.modules)
