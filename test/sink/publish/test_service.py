"""FleetService lifecycle: start/stop/pause/resume/status (fleet streaming spec §2/§5)."""

import dataclasses
import importlib
import json
import pathlib
import sys
import time
import types

import pyarrow as pa
import pytest
import yaml

from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import StreamConfigError
from bagel_mcp.sink.publish import identity as identity_mod
from bagel_mcp.sink.publish import mqtt as publish_mqtt
from bagel_mcp.sink.publish import service as service_mod
from bagel_mcp.sink.publish.identity import Identity
from bagel_mcp.sink.publish.mqtt import MqttPublisher
from bagel_mcp.sink.publish.router import SampleQueue
from bagel_mcp.sink.publish.service import FleetService
from bagel_mcp.sink.publish.spool import Spool
from publish.conftest import (
    FakePublisher,
    FakeSink,
    FakeSinkNoPrivateBuffers,
    FakeWriter,
    _fake_identity,
    _imu_streams,
    _imu_struct,
    _wait_until,
)
from publish.test_identity import VALID_TOKEN, fake_renew_server, fake_server

# Re-exported so pytest picks them up as fixtures in this module too (they're
# only *used* below via the `fake_server`/`fake_renew_server` parameter names).
__all__ = ["fake_renew_server", "fake_server"]


def test_service_module_does_not_import_paho_eagerly(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [m for m in sys.modules if m == "paho" or m.startswith("paho.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delitem(sys.modules, "bagel_mcp.sink.publish.service", raising=False)
    importlib.import_module("bagel_mcp.sink.publish.service")
    assert not any(m == "paho" or m.startswith("paho.") for m in sys.modules)


class TestStart:
    def test_wires_taps_and_publishes_schema_on_first_pump(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")
        service = FleetService(sink=sink, streams=_imu_streams(), publisher=pub, spool=spool)

        service.start()
        try:
            assert writer._tap is not None
            assert _wait_until(lambda: bool(pub.schema_calls))
            assert pub.schema_calls[0] == {
                "v": 1,
                "channels": [
                    {
                        "c": "imu.x",
                        "type": "number",
                        "unit": None,
                        "source_topic": "/imu",
                        "source_field": "x",
                    }
                ],
            }
        finally:
            service.stop()

    def test_unsubscribed_topic_raises_stream_config_error(self, tmp_path: pathlib.Path) -> None:
        sink = FakeSink({})  # /imu never subscribed
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        with pytest.raises(StreamConfigError):
            service.start()

    def test_live_sample_flows_to_channels(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")
        service = FleetService(sink=sink, streams=_imu_streams(), publisher=pub, spool=spool)

        service.start()
        try:
            assert _wait_until(lambda: bool(pub.schema_calls))
            writer.feed("/imu", 1.0, {"x": 3.5})
            assert _wait_until(lambda: bool(pub.channel_calls))
            samples = pub.channel_calls[0]["samples"]
            assert samples == [{"c": "imu.x", "t": 1.0, "v": 3.5}]
        finally:
            service.stop()

    def test_double_start_raises_runtime_error(self, tmp_path: pathlib.Path) -> None:
        # A double start is a programming error -- raise, don't silently
        # no-op or silently restart the runtime out from under the caller.
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            with pytest.raises(RuntimeError, match="already started"):
                service.start()
        finally:
            service.stop()


class TestSinkSurface:
    """Task 3: `start()` builds taps via `sink.buffer_writer()`, never `sink._buffers`
    directly, plus the `sink`/`streams`/`channels` accessors Task 4 needs."""

    def test_start_works_with_a_sink_that_has_no_private_buffers_attribute(
        self, tmp_path: pathlib.Path
    ) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSinkNoPrivateBuffers({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            assert writer._tap is not None
        finally:
            service.stop()

    def test_sink_property_returns_the_constructor_sink(self, tmp_path: pathlib.Path) -> None:
        sink = FakeSink({})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        assert service.sink is sink

    def test_streams_property_returns_the_constructor_streams(self, tmp_path: pathlib.Path) -> None:
        streams = _imu_streams()
        service = FleetService(
            sink=FakeSink({}),
            streams=streams,
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        assert service.streams is streams

    def test_channels_returns_the_resolved_schema_channels(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            assert service.channels == service._schema_payload["channels"]
        finally:
            service.stop()

    def test_channels_returns_a_copy_not_a_live_reference(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            channels = service.channels
            channels.append({"bogus": "entry"})
            assert service.channels == service._schema_payload["channels"]
            assert {"bogus": "entry"} not in service._schema_payload["channels"]
        finally:
            service.stop()


class TestStop:
    def test_idempotent_and_clears_taps(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        assert writer._tap is not None

        service.stop()
        assert writer._tap is None
        assert pub.close_calls == 1

        service.stop()  # idempotent: no double-close, no error
        assert pub.close_calls == 1

    def test_heartbeat_stops_before_publisher_close(self, tmp_path: pathlib.Path) -> None:
        # The stopped-heartbeat publish happens inside publisher.close(); if the
        # heartbeat thread were still alive it could race a live tick in after
        # that one. Assert ordering by observing no heartbeat ticks land on the
        # publisher AFTER close_calls goes to 1 beyond the close-time state.
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=pub,
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        service.stop()
        assert not service._heartbeat.is_alive()
        # No heartbeat tick may be published by our own thread after stop()
        # returns -- publisher.close() (a FakePublisher no-op here beyond the
        # counter) is the last word, and nothing else calls publish_heartbeat.
        calls_at_stop = len(pub.heartbeat_calls)
        time.sleep(0.05)
        assert len(pub.heartbeat_calls) == calls_at_stop


class TestPauseResume:
    def test_pause_discard_empties_channels_lane(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")
        service = FleetService(sink=sink, streams=_imu_streams(), publisher=pub, spool=spool)
        service.start()
        try:
            seq = spool.next_seq("channels")
            spool.append("channels", seq, {"v": 1, "samples": []})
            assert list(spool.pending("channels"))

            service.pause(discard=True)
            assert list(spool.pending("channels")) == []
            assert writer._tap is None
        finally:
            service.stop()

    def test_pause_without_discard_keeps_channels_lane(self, tmp_path: pathlib.Path) -> None:
        # connect_should_fail keeps the router offline for the test's whole
        # life, so the manually-appended record below is guaranteed to still
        # be pending at pause() -- with a live publisher this races the
        # router thread's own _pump, which would drain and ack it first.
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher(connect_should_fail=True)
        spool = Spool(tmp_path / "spool")
        service = FleetService(sink=sink, streams=_imu_streams(), publisher=pub, spool=spool)
        service.start()
        try:
            seq = spool.next_seq("channels")
            spool.append("channels", seq, {"v": 1, "samples": []})

            service.pause(discard=False)
            assert list(spool.pending("channels"))
        finally:
            service.stop()

    def test_pause_discard_true_while_already_paused_still_empties_backlog(
        self, tmp_path: pathlib.Path
    ) -> None:
        """P2 (Codex round 3): an explicit discard request must actually
        discard even when the service was already paused -- the already-
        paused early-return used to skip the discard entirely, silently
        keeping backlog a caller explicitly asked to drop."""
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher(connect_should_fail=True)
        spool = Spool(tmp_path / "spool")
        service = FleetService(sink=sink, streams=_imu_streams(), publisher=pub, spool=spool)
        service.start()
        try:
            seq = spool.next_seq("channels")
            spool.append("channels", seq, {"v": 1, "samples": []})

            service.pause(discard=False)  # already offline now; backlog kept
            assert list(spool.pending("channels"))

            service.pause(discard=True)  # same already-paused state, discard=True this time
            assert list(spool.pending("channels")) == []
        finally:
            service.stop()

    def test_pause_discard_true_twice_in_a_row_discards_both_times(
        self, tmp_path: pathlib.Path
    ) -> None:
        """The other order: discard=True while running, then more backlog
        accrues while paused, then discard=True again (now already-paused)
        must drop that too -- not just the first call's."""
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher(connect_should_fail=True)
        spool = Spool(tmp_path / "spool")
        service = FleetService(sink=sink, streams=_imu_streams(), publisher=pub, spool=spool)
        service.start()
        try:
            seq = spool.next_seq("channels")
            spool.append("channels", seq, {"v": 1, "samples": []})

            service.pause(discard=True)
            assert list(spool.pending("channels")) == []

            seq2 = spool.next_seq("channels")
            spool.append("channels", seq2, {"v": 1, "samples": []})
            assert list(spool.pending("channels"))

            service.pause(discard=True)  # already paused; must discard again
            assert list(spool.pending("channels")) == []
        finally:
            service.stop()

    def test_pause_and_resume_are_idempotent_and_restart_threads(
        self, tmp_path: pathlib.Path
    ) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        try:
            first_router = service._router
            service.pause()
            assert not first_router.is_alive()
            assert writer._tap is None
            closes_after_first_pause = pub.close_calls

            service.pause()  # idempotent: no second close, no error
            assert pub.close_calls == closes_after_first_pause

            service.resume()
            assert writer._tap is not None
            assert service._router is not first_router
            assert service._router.is_alive()

            service.resume()  # idempotent: no error, no second restart
            assert service._router.is_alive()
        finally:
            service.stop()


class TestPauseStopHardening:
    """Rider (c): `pause()`'s teardown is wrapped in try/finally, mirroring
    `stop()`'s existing shape, so `publisher.close(reason="paused")` and the
    `paused` flag always run even when a teardown step raises. The event
    emitter's own `_final_flush` (events.py) separately gains a broad
    try/except so an `engine.flush` failure never propagates out of
    `emitter.stop()` at all -- both together mean `stop()`/`pause()` always
    complete and close the publisher with the right reason."""

    def test_pause_completes_and_closes_publisher_when_engine_flush_raises(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        try:

            def boom(*_a: object, **_kw: object) -> list:
                raise RuntimeError("flush exploded")

            monkeypatch.setattr(service._engine, "flush", boom)

            service.pause()  # must not raise

            assert pub.close_reasons == ["paused"]
            assert service.paused is True
        finally:
            service.stop()

    def test_stop_completes_and_closes_publisher_when_engine_flush_raises(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()

        def boom(*_a: object, **_kw: object) -> list:
            raise RuntimeError("flush exploded")

        monkeypatch.setattr(service._engine, "flush", boom)

        service.stop()  # must not raise

        assert pub.close_reasons == ["stopped"]

    def test_pause_closes_publisher_and_sets_paused_flag_even_if_heartbeat_stop_raises(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Independent of the events.py fix above: any OTHER teardown step
        raising (heartbeat.stop, here) must still leave the publisher closed
        with reason="paused" and the paused flag set, per pause()'s new
        try/finally -- the exception itself still propagates (mirrors
        stop()'s existing contract), but the service lands in a consistent,
        re-enterable state."""
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        try:

            def boom() -> None:
                raise RuntimeError("heartbeat stop exploded")

            monkeypatch.setattr(service._heartbeat, "stop", boom)

            with pytest.raises(RuntimeError, match="heartbeat stop exploded"):
                service.pause()

            assert pub.close_reasons == ["paused"]
            assert service.paused is True
        finally:
            # Restore the real heartbeat.stop before cleanup -- boom() never
            # signaled the heartbeat thread's own stop event, so a real
            # stop() call is still needed (and still safe) to join it.
            monkeypatch.undo()
            service.stop()


class TestPauseReasonAndPausedProperty:
    """Task 4: `pause()`'s clean-stop heartbeat carries `reason="paused"` (spec §3);
    `stop()` keeps the default `"stopped"`. `paused` exposes `_started and _paused`
    for `control.fleet_status()`'s "running"/"paused"/"stopped" service state."""

    def test_pause_closes_with_reason_paused(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        try:
            service.pause()
            assert pub.close_reasons == ["paused"]
        finally:
            service.stop()

    def test_stop_closes_with_reason_stopped(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        service.stop()
        assert pub.close_reasons == ["stopped"]

    def test_pause_then_stop_records_both_reasons_in_order(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        service.pause()
        service.resume()
        service.stop()
        assert pub.close_reasons == ["paused", "stopped"]

    def test_paused_property_truth_table(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        assert service.paused is False  # fresh: never started

        service.start()
        try:
            assert service.paused is False  # started, not paused

            service.pause()
            assert service.paused is True  # paused

            service.resume()
            assert service.paused is False  # resumed
        finally:
            service.stop()
        assert service.paused is False  # stopped


class TestStatus:
    def test_shape_and_json_serializable(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        try:
            status = service.status()
            json.dumps(status)  # must not raise: plain JSON-able
            assert set(status) == {
                "online",
                "backoff",
                "queue",
                "skipped",
                "spool",
                "reconnects",
                "subscriptions",
                "channels_active",
                "router_alive",
                "router_error",
                "heartbeat_spool_failures",
                "heartbeat_alive",
                "heartbeat_error",
                "cert_expires_at",
                "events",
            }
            assert status["events"]["rules"] == 0
            assert status["events"]["artifacts"] == {"bytes": 0, "files": 0}
            assert status["subscriptions"] == ["/imu"]
            assert status["channels_active"] == 1
            assert set(status["queue"]) == {"depth", "dropped"}
            assert isinstance(status["spool"], dict)
            assert status["router_alive"] is True
            assert status["router_error"] is None
            assert status["heartbeat_spool_failures"] == 0
            assert status["heartbeat_alive"] is True
            assert status["heartbeat_error"] is None
            assert status["cert_expires_at"] is None  # no identity wired in this test
        finally:
            service.stop()

    def test_before_start_is_safe_and_json_serializable(self, tmp_path: pathlib.Path) -> None:
        sink = FakeSink({})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        status = service.status()
        json.dumps(status)
        assert status["online"] is False
        assert status["router_alive"] is False
        assert status["heartbeat_alive"] is False
        assert status["heartbeat_error"] is None
        assert status["events"]["rules"] == 0
        assert status["events"]["artifacts"] == {"bytes": 0, "files": 0}

    def test_dead_router_is_visible(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink, streams=_imu_streams(), publisher=pub, spool=Spool(tmp_path / "spool")
        )
        service.start()
        try:
            assert _wait_until(lambda: bool(pub.schema_calls))

            def boom(*_a: object, **_kw: object) -> None:
                raise RuntimeError("core exploded")

            service._router._core.offer = boom  # type: ignore[method-assign]
            writer.feed("/imu", 1.0, {"x": 1.0})

            assert _wait_until(lambda: not service._router.is_alive())
            status = service.status()
            json.dumps(status)
            assert status["router_alive"] is False
            assert status["router_error"] is not None and "core exploded" in status["router_error"]
        finally:
            service.stop()


class TestIdentityWiring:
    def test_cert_expires_at_none_without_identity(self, tmp_path: pathlib.Path) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            assert service.status()["cert_expires_at"] is None
            assert _wait_until(lambda: service._heartbeat.is_alive())
        finally:
            service.stop()

    def test_cert_expires_at_flows_into_status_and_heartbeat_with_identity(
        self, tmp_path: pathlib.Path
    ) -> None:
        identity = _fake_identity(tmp_path, expires_at="2027-06-01T00:00:00Z")
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=pub,
            spool=Spool(tmp_path / "spool"),
            identity=identity,
        )
        service.start()
        try:
            assert service.status()["cert_expires_at"] == "2027-06-01T00:00:00Z"
            payload = service._heartbeat_payload()
            assert payload["cert_expires_at"] == "2027-06-01T00:00:00Z"
        finally:
            service.stop()

    def test_no_identity_wires_no_renewal_check_into_heartbeat(
        self, tmp_path: pathlib.Path
    ) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            assert service._heartbeat._renewal_check is None
        finally:
            service.stop()

    def test_identity_wires_renewal_check_into_heartbeat(self, tmp_path: pathlib.Path) -> None:
        identity = _fake_identity(tmp_path)
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=identity,
        )
        service.start()
        try:
            # Bound methods aren't cached (`obj.meth is obj.meth` is False in
            # general), so compare the underlying function and the bound
            # instance rather than object identity of the bound method itself.
            wired = service._heartbeat._renewal_check
            assert wired is not None
            assert wired.__func__ is FleetService._renewal_check
            assert wired.__self__ is service
        finally:
            service.stop()

    def test_renewal_check_calls_renew_when_due_and_updates_identity(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Exercises `_renewal_check` directly rather than via a running
        # HeartbeatThread -- a live service.start() would tick (and thus
        # call this same closure through the real thread) immediately and
        # asynchronously, racing this test's own explicit call.
        old_identity = _fake_identity(tmp_path, expires_at="2026-09-05T00:00:00Z")  # soon
        # The real identity.renew() returns a new Identity pointing at fresh,
        # versioned file basenames (the pointer-commit scheme -- see
        # identity.py's TestRenewPointerCommitCrashSemantics), not the same
        # key_path/cert_path/ca_path as before. This fake mirrors that shape
        # rather than only changing expires_at, so this test would catch a
        # bug where the service's wiring somehow held onto stale paths
        # instead of the whole new Identity renew() hands back.
        directory = tmp_path / "identity"
        new_identity = dataclasses.replace(
            old_identity,
            expires_at="2027-09-05T00:00:00Z",
            key_path=directory / "robot-999.key",
            cert_path=directory / "robot-999.crt",
            ca_path=directory / "ca-999.crt",
        )
        renew_calls: list[Identity] = []

        monkeypatch.setattr(service_mod, "should_attempt_renewal", lambda *a, **kw: True)

        def fake_renew(identity: Identity) -> Identity:
            renew_calls.append(identity)
            return new_identity

        monkeypatch.setattr(service_mod, "renew", fake_renew)

        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=old_identity,
        )

        service._renewal_check()

        assert renew_calls == [old_identity]
        assert service._identity is new_identity
        assert service._identity.key_path == directory / "robot-999.key"
        assert service._identity.key_path != old_identity.key_path
        assert service.status()["cert_expires_at"] == "2027-09-05T00:00:00Z"
        assert service._last_renewal_attempt_at is not None

    def test_busy_lock_deferral_retries_on_the_next_tick(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A renewal deferred on a busy identity lock must not start the
        24 h back-off: the very next heartbeat tick tries again."""
        old_identity = _fake_identity(tmp_path, expires_at="2026-09-05T00:00:00Z")  # due
        new_identity = dataclasses.replace(old_identity, expires_at="2027-09-05T00:00:00Z")
        calls: list[Identity] = []
        deferred: list[bool] = []

        def fake_renew(identity: Identity) -> Identity | None:
            calls.append(identity)
            if len(calls) == 1:
                deferred.append(True)  # the identity lock was busy
                return None
            return new_identity

        def fake_renewal_deferred(_identity: Identity) -> bool:
            return bool(deferred and deferred.pop())

        monkeypatch.setattr(service_mod, "renew", fake_renew)
        monkeypatch.setattr(service_mod, "renewal_deferred", fake_renewal_deferred)
        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=old_identity,
        )

        service._renewal_check()  # deferred
        assert service._last_renewal_attempt_at is None
        service._renewal_check()  # next tick: real should_attempt_renewal says due again

        assert len(calls) == 2
        assert service._identity is new_identity

    def test_failed_renewal_still_backs_off(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old_identity = _fake_identity(tmp_path, expires_at="2026-09-05T00:00:00Z")  # due
        calls: list[Identity] = []

        def fake_renew(identity: Identity) -> None:
            calls.append(identity)  # a genuine failure: no deferral marked

        monkeypatch.setattr(service_mod, "renew", fake_renew)
        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=old_identity,
        )

        service._renewal_check()
        service._renewal_check()

        assert len(calls) == 1  # daily back-off holds after a real failure
        assert service._last_renewal_attempt_at is not None

    def test_renewal_check_skips_when_not_due(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        identity = _fake_identity(tmp_path, expires_at="2030-01-01T00:00:00Z")  # far off

        monkeypatch.setattr(service_mod, "should_attempt_renewal", lambda *a, **kw: False)

        def fail_if_called(identity: Identity) -> Identity:
            raise AssertionError("renew() must not be called when not due")

        monkeypatch.setattr(service_mod, "renew", fail_if_called)

        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=identity,
        )

        service._renewal_check()

        assert service._identity is identity
        assert service._last_renewal_attempt_at is None

    def test_renewal_check_leaves_identity_unchanged_when_renew_returns_none(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        identity = _fake_identity(tmp_path, expires_at="2026-09-05T00:00:00Z")

        monkeypatch.setattr(service_mod, "should_attempt_renewal", lambda *a, **kw: True)
        monkeypatch.setattr(service_mod, "renew", lambda identity: None)

        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=identity,
        )

        service._renewal_check()

        assert service._identity is identity  # unchanged: renew() reported no update
        assert service._last_renewal_attempt_at is not None  # attempt still recorded

    def test_heartbeat_tick_invokes_renewal_check_and_survives_its_exception(
        self, tmp_path: pathlib.Path
    ) -> None:
        identity = _fake_identity(tmp_path, expires_at="2030-01-01T00:00:00Z")
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),
            publisher=pub,
            spool=Spool(tmp_path / "spool"),
            identity=identity,
        )
        service._renewal_check = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
        service.start()
        try:
            # The hook raises on every tick; the heartbeat thread must stay
            # alive and keep publishing regardless.
            assert _wait_until(lambda: bool(pub.heartbeat_calls))
            assert service._heartbeat.is_alive()
        finally:
            service.stop()


class TestLastRenewalAttemptSeedsFromIdentity:
    """IMPORTANT fix: the daily rate limit must survive a process restart.

    `FleetService` used to always start with `_last_renewal_attempt_at =
    None`, regardless of what `identity.yaml` had on disk -- so a
    crashlooping robot inside the 30-day renewal window would fire a fresh
    renewal attempt roughly every restart, ignoring the daily rate limit.
    """

    def test_recent_on_disk_attempt_blocks_a_renewal_check_right_after_construction(
        self, tmp_path: pathlib.Path
    ) -> None:
        identity = _fake_identity(tmp_path, expires_at="2026-09-05T00:00:00Z")  # within window
        identity = dataclasses.replace(
            identity, last_renewal_attempt_at=time.time() - 3600
        )  # 1h ago -- well inside the 1-day rate limit

        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=identity,
        )

        # Seeded at construction time, not left at None.
        assert service._last_renewal_attempt_at == identity.last_renewal_attempt_at

        def fail_if_called(identity: Identity) -> Identity:
            raise AssertionError(
                "renew() must not be called: rate-limited by the seeded "
                "last_renewal_attempt_at, even on a freshly constructed service"
            )

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(service_mod, "renew", fail_if_called)
            service._renewal_check()  # real should_attempt_renewal: must see "not due"

    def test_no_on_disk_attempt_allows_an_immediate_renewal_check(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        identity = _fake_identity(tmp_path, expires_at="2026-09-05T00:00:00Z")
        assert identity.last_renewal_attempt_at is None

        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
            identity=identity,
        )
        assert service._last_renewal_attempt_at is None

        renew_calls = []
        monkeypatch.setattr(service_mod, "renew", lambda ident: renew_calls.append(ident) or None)

        service._renewal_check()

        assert renew_calls == [identity]


class _FakeTlsCapturingPahoClient:
    """A minimal fake paho client that just records the kwargs `tls_set` got.

    Module-level (rather than nested in the test) purely to keep the test
    function's own cyclomatic complexity down -- this class carries no
    branching logic of its own.
    """

    def __init__(self) -> None:
        self.tls: dict[str, object] | None = None
        self._connected = False

    def will_set(self, *args: object, **kwargs: object) -> None:
        pass

    def tls_set(self, **kwargs: object) -> None:
        self.tls = kwargs

    def username_pw_set(self, *args: object, **kwargs: object) -> None:
        pass

    def connect(self, host: str, port: int, keepalive: int = 60) -> None:
        self._connected = True

    def loop_start(self) -> None:
        pass

    def loop_stop(self) -> None:
        pass

    def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected


def _install_fake_tls_capturing_paho(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Monkeypatch `publish_mqtt._paho` with a fake whose Client is `_FakeTlsCapturingPahoClient`.

    Returns a holder dict populated with the live client under "client" once
    `MqttPublisher.connect()` builds one -- same pattern as
    test_mqtt_publisher.py's `fake` fixture.
    """
    holder: dict[str, object] = {}

    def fake_client(**kwargs: object) -> _FakeTlsCapturingPahoClient:
        holder["client"] = _FakeTlsCapturingPahoClient()
        return holder["client"]

    fake_paho_module = types.SimpleNamespace(
        Client=fake_client,
        CallbackAPIVersion=types.SimpleNamespace(VERSION2="v2"),
        MQTTv5=5,
    )
    monkeypatch.setattr(publish_mqtt, "_paho", lambda: fake_paho_module)
    return holder


class TestRenewalReconnectPicksUpNewTlsMaterial:
    """CRITICAL fix: a live MqttPublisher must reconnect with the RENEWED cert/key.

    Before this fix, `MqttPublisher` captured `tls_certfile`/`tls_keyfile`
    paths at construction and never learned about a renewal's pointer swap
    (identity.py's `_commit_renewed_files`, which unlinks the OLD key/cert
    once the new ones are committed) -- so the first reconnect after a
    renewal tried to `tls_set()` with paths to files that no longer exist.

    This drives the real thing end to end: a real `enroll()` + real
    `renew()` against the mini-CA fake HTTP servers from test_identity.py
    (so the old files are genuinely unlinked from disk, not just
    hand-waved), a real `MqttPublisher` (paho faked out, per
    test_mqtt_publisher.py's convention), and `FleetService._renewal_check`
    -- the actual seam that must call `MqttPublisher.set_tls` before a
    caller can safely force a reconnect.
    """

    def test_renewal_check_updates_the_live_publisher_before_next_reconnect(
        self,
        fake_server: str,
        fake_renew_server: str,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        directory = tmp_path / "identity"
        enrolled = identity_mod.enroll(VALID_TOKEN, fake_server, directory)
        # _FakeRenewHandler (test_identity.py) reads the scenario back off
        # the CSR's common name -- "renew-ok" is its happy-path scenario.
        old_identity = dataclasses.replace(
            enrolled, robot_id="renew-ok", enroll_url=fake_renew_server
        )
        # A renewal only commits while identity.yaml still describes the
        # identity it started from, so keep the document in step.
        doc = yaml.safe_load((directory / "identity.yaml").read_text())
        doc.update(robot_id="renew-ok", enroll_url=fake_renew_server)
        (directory / "identity.yaml").write_text(yaml.safe_dump(doc))
        old_key_path, old_cert_path, old_ca_path = (
            old_identity.key_path,
            old_identity.cert_path,
            old_identity.ca_path,
        )
        assert old_key_path.exists()  # sanity: real files from a real enroll()

        fake_paho_client = _install_fake_tls_capturing_paho(monkeypatch)

        publisher = MqttPublisher(
            broker_url=old_identity.broker_url,
            tenant=old_identity.tenant,
            robot=old_identity.robot_id,
            tls_ca_certs=str(old_identity.ca_path),
            tls_certfile=str(old_identity.cert_path),
            tls_keyfile=str(old_identity.key_path),
        )
        publisher.connect()
        assert fake_paho_client["client"].tls == {
            "ca_certs": str(old_ca_path),
            "certfile": str(old_cert_path),
            "keyfile": str(old_key_path),
        }

        service = FleetService(
            sink=FakeSink({}),
            streams=_imu_streams(),
            publisher=publisher,
            spool=Spool(tmp_path / "spool"),
            identity=old_identity,
        )
        monkeypatch.setattr(service_mod, "should_attempt_renewal", lambda *a, **kw: True)

        service._renewal_check()  # runs the REAL renew() against fake_renew_server

        new_identity = service._identity
        assert new_identity is not old_identity
        assert new_identity.key_path != old_key_path
        # The pointer-swap's cleanup step really did unlink the old files.
        assert not old_key_path.exists()
        assert not old_cert_path.exists()

        publisher.connect()  # forced reconnect, e.g. the router's backoff retry

        assert fake_paho_client["client"].tls == {
            "ca_certs": str(new_identity.ca_path),
            "certfile": str(new_identity.cert_path),
            "keyfile": str(new_identity.key_path),
        }


# -- Task 7: event-rule wiring (emitter + engine + artifact store + tap fan-out) ------


def _gps_struct() -> pa.StructType:
    return pa.struct([pa.field("lat", pa.float64())])


def _event_rule(**overrides: object) -> dict:
    rule = {"name": "hard_decel", "topic": "/gps", "predicate": "\"/gps\"['lat'] < -10"}
    rule.update(overrides)
    return rule


class TestEventRuleWiring:
    def test_start_covers_channel_and_event_topics_with_taps(self, tmp_path: pathlib.Path) -> None:
        imu_writer = FakeWriter(_imu_struct())
        gps_writer = FakeWriter(_gps_struct())
        sink = FakeSink({"/imu": imu_writer, "/gps": gps_writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule()]),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            assert imu_writer._tap is not None
            assert gps_writer._tap is not None
            assert sorted(service._writers) == ["/gps", "/imu"]
            assert service._emitter is not None and service._emitter.is_alive()
            assert service._engine is not None
            assert service.status()["events"]["rules"] == 1
        finally:
            service.stop()

    def test_event_rule_on_unsubscribed_topic_raises_and_starts_nothing(
        self, tmp_path: pathlib.Path
    ) -> None:
        imu_writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": imu_writer})  # /gps never subscribed
        service = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule()]),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        with pytest.raises(StreamConfigError) as exc_info:
            service.start()
        assert exc_info.value.field == "events[0].topic"
        assert service._started is False
        assert service._router is None
        assert imu_writer._tap is None  # nothing started, nothing tapped

    def test_bad_event_predicate_raises_at_start(self, tmp_path: pathlib.Path) -> None:
        gps_writer = FakeWriter(_gps_struct())
        sink = FakeSink({"/imu": FakeWriter(_imu_struct()), "/gps": gps_writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule(predicate="this is not (( sql")]),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        with pytest.raises(StreamConfigError) as exc_info:
            service.start()
        assert exc_info.value.field == "events[0].predicate"
        assert service._started is False
        assert service._router is None

    def test_zero_event_rules_still_runs_the_emitter_with_an_armed_health_schedule(
        self, tmp_path: pathlib.Path
    ) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(),  # no events at all
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            assert service._emitter is not None and service._emitter.is_alive()
            events_status = service.status()["events"]
            assert events_status["rules"] == 0
            assert _wait_until(
                lambda: service.status()["events"]["health"]["next_report_at"] is not None
            )
        finally:
            service.stop()

    def test_stop_pause_stop_the_emitter_and_resume_builds_a_fresh_one(
        self, tmp_path: pathlib.Path
    ) -> None:
        gps_writer = FakeWriter(_gps_struct())
        sink = FakeSink({"/imu": FakeWriter(_imu_struct()), "/gps": gps_writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule()]),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            first = service._emitter
            assert first.is_alive()
            service.pause()
            assert not first.is_alive()

            service.resume()
            assert service._emitter is not first
            assert service._emitter.is_alive()
        finally:
            service.stop()
        assert not service._emitter.is_alive()

    def test_artifact_store_built_only_when_a_rule_requests_mcap(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path / "cache"))
        gps_writer = FakeWriter(_gps_struct())
        sink = FakeSink({"/imu": FakeWriter(_imu_struct()), "/gps": gps_writer})

        plain = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule()]),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool-plain"),
        )
        plain.start()
        try:
            assert plain._artifact_store is None
            assert plain.status()["events"]["artifacts"] == {"bytes": 0, "files": 0}
        finally:
            plain.stop()

        with_artifact = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule(artifact="mcap")]),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool-mcap"),
        )
        with_artifact.start()
        try:
            assert with_artifact._artifact_store is not None
            assert with_artifact.status()["events"]["artifacts"] == {"bytes": 0, "files": 0}
        finally:
            with_artifact.stop()


class TestTapFanOut:
    def test_fanout_tap_puts_one_sample_into_every_target_queue(self) -> None:
        first, second = SampleQueue(10), SampleQueue(10)
        tap = service_mod._fanout_tap([first, second])
        tap("/imu", 1.0, {"x": 1.0})
        assert first.depth == 1
        assert second.depth == 1
        assert first.drain(max_items=10, timeout_s=0.0) == [("/imu", 1.0, {"x": 1.0})]
        assert second.drain(max_items=10, timeout_s=0.0) == [("/imu", 1.0, {"x": 1.0})]

    def test_topic_serving_both_channel_and_event_feeds_both_queues(
        self, tmp_path: pathlib.Path
    ) -> None:
        writer = FakeWriter(_imu_struct())
        sink = FakeSink({"/imu": writer})
        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")
        service = FleetService(
            sink=sink,
            streams=_imu_streams(
                events=[_event_rule(topic="/imu", predicate="\"/imu\"['x'] < -10")]
            ),
            publisher=pub,
            spool=spool,
        )
        service.start()
        try:
            assert service._tap_targets["/imu"] == [service._queue, service._event_queue]
            assert _wait_until(lambda: bool(pub.schema_calls))
            writer.feed("/imu", 1.0, {"x": -12.0})
            # The one sample must reach BOTH halves: the channel batch...
            assert _wait_until(lambda: bool(pub.channel_calls))
            # ...and the event engine -- the rule fires into the events lane,
            # which the router pumps out to the publisher (and acks, so the
            # published call is the stable thing to observe, not `pending`).
            assert _wait_until(lambda: bool(pub.event_calls))
            assert pub.event_calls[0]["name"] == "hard_decel"
        finally:
            service.stop()

    def test_channel_only_topic_never_reaches_the_emitter_queue(
        self, tmp_path: pathlib.Path
    ) -> None:
        imu_writer = FakeWriter(_imu_struct())
        gps_writer = FakeWriter(_gps_struct())
        sink = FakeSink({"/imu": imu_writer, "/gps": gps_writer})
        service = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule()]),
            publisher=FakePublisher(),
            spool=Spool(tmp_path / "spool"),
        )
        service.start()
        try:
            assert service._tap_targets["/imu"] == [service._queue]
            assert service._tap_targets["/gps"] == [service._event_queue]
        finally:
            service.stop()


class TestHealthInputsClosure:
    def test_events_counters_are_flattened_and_health_report_builds_end_to_end(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Task-6 rider: `predicate_errors` must reach HealthInputs as a SINGLE
        INT (summed across rules) -- the raw per-rule dict from
        `EventEngine.counters()` would crash the events_pipeline check."""
        (tmp_path / "cache").mkdir()  # disk_free() stats it inside the closure
        monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path / "cache"))
        gps_writer = FakeWriter(_gps_struct())
        sink = FakeSink({"/imu": FakeWriter(_imu_struct()), "/gps": gps_writer})
        spool = Spool(tmp_path / "spool")
        service = FleetService(
            sink=sink,
            streams=_imu_streams(events=[_event_rule()]),
            publisher=FakePublisher(),
            spool=spool,
        )
        service.start()
        try:
            # A wrongly-typed live message makes the predicate raise (pyarrow
            # conversion error) -- counted per-rule inside the engine.
            gps_writer.feed("/gps", 1.0, {"lat": "not-a-number"})
            assert _wait_until(
                lambda: service._engine.counters()["predicate_errors"]["hard_decel"] == 1
            )

            inputs = service._health_inputs()
            assert inputs.events_counters["predicate_errors"] == 1  # an int, not a dict
            assert set(inputs.events_counters) == {
                "queue_depth",
                "dropped",
                "predicate_errors",
                "fired",
                "suppressed",
            }

            # End to end: the emitter's own health path builds and spools a
            # report from that closure without tripping over the counters.
            service._emitter._emit_health(time.time())
            reports = [p for _, p in spool.pending("events") if p["name"] == "health_report"]
            assert len(reports) == 1
            checks = {c["name"]: c for c in reports[0]["summary"]["checks"]}
            assert checks["events_pipeline"]["status"] == "warn"
            assert checks["events_pipeline"]["metrics"]["predicate_errors"] == 1
        finally:
            service.stop()
