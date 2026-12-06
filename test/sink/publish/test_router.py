"""SampleQueue: bounded, drop-oldest, counted (spec §4).

RouterCore: extraction, rate-capping, batch-building (spec §2/§4).
"""

import importlib
import pathlib
import sys
import time

import pyarrow as pa
import pytest

from bagel_mcp.message.base import AccessPath
from bagel_mcp.sink.publish import router as router_mod
from bagel_mcp.sink.publish import spool as spool_mod
from bagel_mcp.sink.publish.config import ResolvedChannel
from bagel_mcp.sink.publish.publisher import Publisher, PublishError
from bagel_mcp.sink.publish.router import RouterCore, SampleQueue, StreamRouter, extract_value
from bagel_mcp.sink.publish.spool import Spool


class TestSampleQueue:
    def test_put_and_drain_fifo(self) -> None:
        q = SampleQueue(maxsize=10)
        for i in range(3):
            q.put(("/imu", float(i), {"n": i}))
        got = q.drain(max_items=10, timeout_s=0.01)
        assert [s[1] for s in got] == [0.0, 1.0, 2.0]
        assert q.depth == 0

    def test_overflow_drops_oldest_and_counts(self) -> None:
        q = SampleQueue(maxsize=3)
        for i in range(5):
            q.put(("/imu", float(i), {}))
        assert q.dropped == 2
        got = q.drain(max_items=10, timeout_s=0.01)
        assert [s[1] for s in got] == [2.0, 3.0, 4.0]

    def test_drain_respects_max_items(self) -> None:
        q = SampleQueue(maxsize=10)
        for i in range(6):
            q.put(("/t", float(i), {}))
        got = q.drain(max_items=4, timeout_s=0.01)
        assert len(got) == 4 and q.depth == 2

    def test_drain_times_out_empty(self) -> None:
        q = SampleQueue(maxsize=4)
        assert q.drain(max_items=4, timeout_s=0.01) == []

    def test_as_tap_feeds_queue(self) -> None:
        q = SampleQueue(maxsize=4)
        tap = q.as_tap()
        tap("/imu", 1.0, {"x": 1})
        assert q.depth == 1


def test_router_module_does_not_import_paho_eagerly(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [m for m in sys.modules if m == "paho" or m.startswith("paho.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delitem(sys.modules, "bagel_mcp.sink.publish.router", raising=False)
    importlib.import_module("bagel_mcp.sink.publish.router")
    assert not any(m == "paho" or m.startswith("paho.") for m in sys.modules)


def _chan(
    name: str, topic: str, path: list[str], rate_hz: float, type_: str = "number"
) -> ResolvedChannel:
    return ResolvedChannel(
        name=name,
        type=type_,
        source_topic=topic,
        source_field=".".join(path),
        rate_hz=rate_hz,
        paths={"value": AccessPath(path=path, pa_type=pa.float64())},
    )


class TestExtractValue:
    def test_nested(self) -> None:
        assert extract_value({"a": {"b": 3.5}}, ["a", "b"]) == 3.5

    def test_missing_raises_keyerror(self) -> None:
        import pytest

        with pytest.raises(KeyError):
            extract_value({"a": {}}, ["a", "b"])


class TestRateCapAndBatch:
    def test_last_sample_per_interval_wins(self) -> None:
        core = RouterCore([_chan("imu.x", "/imu", ["x"], rate_hz=1.0)], flush_interval_s=1.0)
        # three samples inside the same 1 Hz slot: last wins
        core.offer("/imu", 10.1, {"x": 1.0})
        core.offer("/imu", 10.5, {"x": 2.0})
        core.offer("/imu", 10.9, {"x": 3.0})
        # next slot
        core.offer("/imu", 11.2, {"x": 4.0})
        batch = core.flush(t_batch=12.0)
        assert [(s["t"], s["v"]) for s in batch["samples"]] == [(10.9, 3.0), (11.2, 4.0)]
        assert batch["v"] == 1 and "seq" not in batch

    def test_channels_from_other_topics_ignored(self) -> None:
        core = RouterCore([_chan("imu.x", "/imu", ["x"], 5.0)], flush_interval_s=1.0)
        core.offer("/other", 1.0, {"x": 9.9})
        assert core.flush(2.0) is None

    def test_missing_field_skipped_and_counted(self) -> None:
        core = RouterCore([_chan("imu.x", "/imu", ["x"], 5.0)], flush_interval_s=1.0)
        core.offer("/imu", 1.0, {"y": 1.0})
        assert core.skipped == 1 and core.flush(2.0) is None

    def test_geo_channel_builds_object(self) -> None:
        chan = ResolvedChannel(
            name="odom.geo",
            type="geo",
            source_topic="/odom",
            source_field="lat=a,lon=b",
            rate_hz=1.0,
            paths={
                "lat": AccessPath(path=["a"], pa_type=pa.float64()),
                "lon": AccessPath(path=["b"], pa_type=pa.float64()),
            },
        )
        core = RouterCore([chan], flush_interval_s=1.0)
        core.offer("/odom", 3.0, {"a": 37.1, "b": -122.0})
        (sample,) = core.flush(4.0)["samples"]
        assert sample["c"] == "odom.geo" and sample["v"] == {"lat": 37.1, "lon": -122.0}

    def test_flush_empties_and_orders_across_channels(self) -> None:
        core = RouterCore(
            [_chan("a.x", "/a", ["x"], 10.0), _chan("b.x", "/b", ["x"], 10.0)],
            flush_interval_s=1.0,
        )
        core.offer("/b", 2.0, {"x": 2.0})
        core.offer("/a", 1.0, {"x": 1.0})
        batch = core.flush(3.0)
        assert [s["t"] for s in batch["samples"]] == [1.0, 2.0]
        assert core.flush(4.0) is None

    def test_should_flush_on_size_or_interval(self) -> None:
        core = RouterCore([_chan("a.x", "/a", ["x"], 50.0)], flush_interval_s=1.0, max_samples=2)
        core.flush(0.0)  # set _last_flush
        assert not core.should_flush(now=0.5, pending_count=1)
        assert core.should_flush(now=0.5, pending_count=2)
        assert core.should_flush(now=1.6, pending_count=0)

    def test_flush_caps_batch_at_max_samples_leaving_remainder_pending(self) -> None:
        # Codex review (3909414784): flush() used to empty the entire
        # `_pending` dict into ONE batch regardless of size -- should_flush()
        # only used max_samples as a *trigger* threshold, not a cap on
        # flush()'s output. A wide manifest (many channels distinct-slot-win
        # in the same interval) could produce an arbitrarily large batch.
        # flush() now caps its OWN output at max_samples, leaving the
        # remainder in `_pending` for a subsequent flush() call.
        core = RouterCore(
            [_chan(f"c{i}.x", f"/c{i}", ["x"], rate_hz=50.0) for i in range(5)],
            flush_interval_s=1.0,
            max_samples=2,
        )
        for i in range(5):
            core.offer(f"/c{i}", float(i) * 0.01, {"x": float(i)})
        assert core.pending_count == 5

        batch1 = core.flush(t_batch=1.0)
        assert batch1 is not None and len(batch1["samples"]) == 2
        assert core.pending_count == 3

        batch2 = core.flush(t_batch=1.0)
        assert batch2 is not None and len(batch2["samples"]) == 2
        assert core.pending_count == 1

        batch3 = core.flush(t_batch=1.0)
        assert batch3 is not None and len(batch3["samples"]) == 1
        assert core.pending_count == 0

        assert core.flush(t_batch=1.0) is None  # fully drained

        # Global t-order is preserved across chunk boundaries.
        all_ts = [s["t"] for b in (batch1, batch2, batch3) for s in b["samples"]]
        assert all_ts == sorted(all_ts)
        # No sample lost or duplicated across the chunks.
        all_values = {s["v"] for b in (batch1, batch2, batch3) for s in b["samples"]}
        assert all_values == {0.0, 1.0, 2.0, 3.0, 4.0}

    def test_late_sample_for_already_emitted_slot_is_dropped(self) -> None:
        # Slot-survival: once a (channel, slot) has been popped by flush(), a
        # later-arriving offer() for that same slot -- or an earlier one --
        # must not resurrect it into a future batch. Without this guard, a
        # reordered/late sample could re-emit stale data for a slot the
        # subscriber already received.
        core = RouterCore([_chan("imu.x", "/imu", ["x"], rate_hz=1.0)], flush_interval_s=1.0)
        core.offer("/imu", 10.9, {"x": 3.0})  # slot 10
        batch = core.flush(t_batch=11.0)
        assert [(s["t"], s["v"]) for s in batch["samples"]] == [(10.9, 3.0)]

        # A late sample lands for the same (already-emitted) slot 10.
        core.offer("/imu", 10.95, {"x": 99.0})
        assert core.pending_count == 0
        assert core.flush(t_batch=12.0) is None

        # The next slot still works normally afterward.
        core.offer("/imu", 11.4, {"x": 5.0})
        batch2 = core.flush(t_batch=13.0)
        assert [(s["t"], s["v"]) for s in batch2["samples"]] == [(11.4, 5.0)]


class FakePublisher(Publisher):
    """In-memory Publisher double: records calls, can be told to fail."""

    def __init__(
        self, *, connect_should_fail: bool = False, channel_publish_delay_s: float = 0.0
    ) -> None:
        self.connect_should_fail = connect_should_fail
        self.connect_calls = 0
        self.schema_calls: list[dict] = []
        self.channel_calls: list[dict] = []
        self.event_calls: list[dict] = []
        self.calls: list[str] = []  # kinds, in call order -- lets tests assert interleaving
        self._fail_channel_publishes = 0
        self._fail_event_publishes = 0
        self._channel_publish_delay_s = channel_publish_delay_s
        self._connected = False

    def connect(self) -> None:
        self.connect_calls += 1
        if self.connect_should_fail:
            raise PublishError("connect failed")
        self._connected = True

    def publish(
        self, kind: str, payload: dict, *, retain: bool = False, timeout_s: float = 10.0
    ) -> None:
        self.calls.append(kind)
        if kind == "schema":
            self.schema_calls.append(payload)
        elif kind == "channels":
            if self._channel_publish_delay_s:
                time.sleep(self._channel_publish_delay_s)
            if self._fail_channel_publishes > 0:
                self._fail_channel_publishes -= 1
                raise PublishError("channels publish failed")
            self.channel_calls.append(payload)
        elif kind == "events":
            if self._fail_event_publishes > 0:
                self._fail_event_publishes -= 1
                raise PublishError("events publish failed")
            self.event_calls.append(payload)
        else:
            raise AssertionError(f"FakePublisher: unexpected kind {kind!r}")

    def close(self) -> None:
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    def fail_next_channel_publishes(self, n: int) -> None:
        self._fail_channel_publishes = n

    def fail_next_event_publishes(self, n: int) -> None:
        self._fail_event_publishes = n


def _router(
    tmp_path: pathlib.Path,
    *,
    rate_hz: float = 1.0,
    flush_interval_s: float = 0.0,
    publisher: Publisher | None = None,
) -> tuple[StreamRouter, SampleQueue, Spool, FakePublisher]:
    core = RouterCore(
        [_chan("imu.x", "/imu", ["x"], rate_hz=rate_hz)], flush_interval_s=flush_interval_s
    )
    q = SampleQueue(maxsize=100)
    spool = Spool(tmp_path / "spool")
    pub = publisher if publisher is not None else FakePublisher()
    router = StreamRouter(core, q, spool, pub, schema_payload={"v": 1, "channels": []})
    return router, q, spool, pub


class TestStreamRouterTick:
    def test_flow_through_acked(self, tmp_path: pathlib.Path) -> None:
        router, q, spool, pub = _router(tmp_path)

        q.put(("/imu", 1.0, {"x": 1.0}))
        router._tick(now=10.0)

        assert router.online
        assert pub.connect_calls == 1
        assert pub.schema_calls == [{"v": 1, "channels": []}]
        assert len(pub.channel_calls) == 1
        assert pub.channel_calls[0]["seq"] == 1
        assert [s["v"] for s in pub.channel_calls[0]["samples"]] == [1.0]
        assert list(spool.pending("channels")) == []

    def test_offline_accumulate_and_backoff_grows(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Deterministic full jitter: always the upper bound, so next_attempt
        # is exactly now + backoff and the test can drive `now` precisely.
        monkeypatch.setattr(router_mod.random, "uniform", lambda _lo, hi: hi)
        pub = FakePublisher(connect_should_fail=True)
        router, q, spool, _ = _router(tmp_path, publisher=pub)

        q.put(("/imu", 1.0, {"x": 1.0}))
        router._tick(now=0.0)
        assert not router.online
        assert router.backoff == 2.0  # min(60, 1.0 * 2)
        assert pub.connect_calls == 1
        assert len(list(spool.pending("channels"))) == 1  # accumulated, unacked

        # Before the backoff deadline (next_attempt == 0.0 + 2.0): no retry.
        q.put(("/imu", 2.0, {"x": 2.0}))
        router._tick(now=0.1)
        assert not router.online
        assert router.backoff == 2.0
        assert pub.connect_calls == 1
        assert len(list(spool.pending("channels"))) == 2  # still accumulating offline

        # At/after the deadline: another attempt, backoff grows again.
        router._tick(now=2.0)
        assert not router.online
        assert router.backoff == 4.0  # min(60, 2.0 * 2)
        assert pub.connect_calls == 2

    def test_recover_republishes_schema_then_replays_spooled_batches_in_order(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(router_mod.random, "uniform", lambda _lo, hi: hi)
        pub = FakePublisher(connect_should_fail=True)
        router, q, spool, _ = _router(tmp_path, publisher=pub)

        q.put(("/imu", 1.0, {"x": 1.0}))
        router._tick(now=0.0)  # fails; batch seq=1 spooled while offline
        assert not router.online and router.backoff == 2.0

        q.put(("/imu", 2.0, {"x": 2.0}))
        router._tick(now=0.1)  # before deadline (2.0): no reconnect attempt
        assert not router.online and pub.connect_calls == 1

        pub.connect_should_fail = False
        q.put(("/imu", 3.0, {"x": 3.0}))
        router._tick(now=2.0)  # deadline reached: recovers, then replays + the live one

        assert router.online
        assert router.backoff == 1.0  # reset on successful reconnect
        assert pub.schema_calls == [{"v": 1, "channels": []}]
        assert [c["seq"] for c in pub.channel_calls] == [1, 2, 3]
        assert [s["v"] for c in pub.channel_calls for s in c["samples"]] == [1.0, 2.0, 3.0]
        assert list(spool.pending("channels")) == []

    def test_publish_failure_mid_replay_stops_and_reschedules(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A failure partway through spool.pending() must not spin: the router
        # goes offline immediately, leaving later seqs unacked for next time.
        monkeypatch.setattr(router_mod.random, "uniform", lambda _lo, hi: hi)
        pub = FakePublisher()
        router, q, spool, _ = _router(tmp_path, publisher=pub)

        q.put(("/imu", 1.0, {"x": 1.0}))
        router._tick(now=0.0)  # online, seq=1 published+acked
        assert router.online and pub.channel_calls[-1]["seq"] == 1

        pub.fail_next_channel_publishes(1)
        q.put(("/imu", 2.0, {"x": 2.0}))
        router._tick(now=1.0)  # seq=2 spooled, then publish fails -> offline
        assert not router.online
        assert router.backoff == 2.0
        assert [seq for seq, _ in spool.pending("channels")] == [2]

        router._tick(now=1.0)  # before deadline (1.0 + 2.0 = 3.0): no retry, no spin
        assert pub.connect_calls == 1  # unchanged: still the initial connect from tick 1
        assert not router.online

        router._tick(now=3.0)  # deadline reached: recovers and replays seq 2
        assert router.online
        assert [c["seq"] for c in pub.channel_calls] == [1, 2]
        assert list(spool.pending("channels")) == []

    def test_pump_checks_stop_event_between_replay_iterations(self, tmp_path: pathlib.Path) -> None:
        # A post-outage backlog can hold thousands of records (the channels
        # lane is size-capped, not count-capped); _pump must notice
        # self._stop_event mid-replay rather than draining the whole
        # backlog first.
        router, _q, spool, pub = _router(tmp_path)
        for seq in range(1, 6):
            spool.append("channels", seq, {"seq": seq, "v": 1, "samples": []})
        router._online = True  # skip _reconnect(); exercise the replay loop directly

        publish = pub.publish

        def publish_then_stop_after_two(
            kind: str, payload: dict, *, retain: bool = False, timeout_s: float = 10.0
        ) -> None:
            publish(kind, payload, retain=retain, timeout_s=timeout_s)
            if kind == "channels" and len(pub.channel_calls) == 2:
                router._stop_event.set()

        pub.publish = publish_then_stop_after_two  # type: ignore[method-assign]

        router._pump(now=0.0)

        assert [c["seq"] for c in pub.channel_calls] == [1, 2]
        # The loop broke before seq 3: unacked, still spooled, correct watermark.
        assert [seq for seq, _ in spool.pending("channels")] == [3, 4, 5]

    def test_pump_returns_immediately_when_stop_event_already_set(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Narrows the stop/reconnect race: if stop() lands while a blocked
        # connect() is in flight, _pump must not fall through into a full
        # publish pass once that connect() finally resolves and _online
        # flips true -- it should bail out before ever calling _reconnect()
        # or publishing anything.
        router, _q, spool, pub = _router(tmp_path)
        spool.append("channels", 1, {"seq": 1, "v": 1, "samples": []})
        router._stop_event.set()

        router._pump(now=0.0)

        assert pub.connect_calls == 0
        assert pub.channel_calls == []
        assert not router.online
        assert [seq for seq, _ in spool.pending("channels")] == [1]


class TestStreamRouterReplayBudget:
    """Full review 10161ab4: `_pump` replayed the whole spooled backlog in
    one pass before the next queue drain, so the bounded drop-oldest queue
    overflowed and fresh samples arriving during a post-outage replay were
    lost."""

    def test_live_samples_survive_a_long_backlog_replay(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(StreamRouter, "PUMP_BUDGET_S", 0.0)
        router, _q, spool, pub = _router(tmp_path, rate_hz=50.0)
        q = SampleQueue(maxsize=2)
        router._queue = q
        backlog = 20
        for seq in range(1, backlog + 1):
            spool.append("channels", seq, {"seq": seq, "v": 1, "samples": []})
        router._online = True

        publish = pub.publish
        produced: list[float] = []

        def publish_while_live_samples_arrive(
            kind: str, payload: dict, *, retain: bool = False, timeout_s: float = 10.0
        ) -> None:
            publish(kind, payload, retain=retain, timeout_s=timeout_s)
            # One fresh tap sample lands per replayed record.
            t = 100.0 + len(produced)
            produced.append(t)
            q.put(("/imu", t, {"x": t}))

        pub.publish = publish_while_live_samples_arrive  # type: ignore[method-assign]

        for _ in range(backlog * 3):
            router._tick(now=1000.0)
            if not list(spool.pending("channels")) and not q.depth:
                break

        assert q.dropped == 0
        delivered = {s["t"] for call in pub.channel_calls for s in call["samples"]}
        # Every live sample but the last (still queued or pending) reached a batch.
        assert set(produced[:backlog]) <= delivered
        assert [c["seq"] for c in pub.channel_calls[:backlog]] == list(range(1, backlog + 1))

    def test_budget_bounds_each_lane_and_events_never_starve_channels(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review round 2: with one shared budget, an events backlog left
        over after every slice kept channels from ever being attempted."""
        monkeypatch.setattr(StreamRouter, "PUMP_BUDGET_S", 0.0)
        router, _q, spool, pub = _router(tmp_path)
        for seq in (1, 2, 3):
            spool.append("events", seq, {"seq": seq})
        for seq in (1, 2):
            spool.append("channels", seq, {"seq": seq, "v": 1, "samples": []})
        router._online = True

        router._pump(now=0.0)
        assert [e["seq"] for e in pub.event_calls] == [1]
        assert [c["seq"] for c in pub.channel_calls] == [1]
        assert pub.calls == ["events", "channels"]

        router._pump(now=0.0)
        assert [e["seq"] for e in pub.event_calls] == [1, 2]
        assert [c["seq"] for c in pub.channel_calls] == [1, 2]

    def test_a_drained_events_lane_never_costs_channels_its_turn(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review round 1: a slow event publish used up the shared budget, so
        a pass that drained the events lane still skipped channels -- every
        tick, with an event arriving per pass."""
        monkeypatch.setattr(StreamRouter, "PUMP_BUDGET_S", 0.0)
        router, _q, spool, pub = _router(tmp_path)
        router._online = True
        for seq in (1, 2, 3):
            spool.append("channels", seq, {"seq": seq, "v": 1, "samples": []})

        for seq in (1, 2, 3):
            spool.append("events", seq, {"seq": seq})
            router._pump(now=0.0)

        assert [e["seq"] for e in pub.event_calls] == [1, 2, 3]
        assert [c["seq"] for c in pub.channel_calls] == [1, 2, 3]


class TestStreamRouterEventsLane:
    def test_pump_publishes_events_before_channels_and_acks_both(
        self, tmp_path: pathlib.Path
    ) -> None:
        router, _q, spool, pub = _router(tmp_path)
        spool.append("events", 1, {"n": 1})
        spool.append("events", 2, {"n": 2})
        spool.append("channels", 1, {"seq": 1, "v": 1, "samples": []})

        router._tick(now=10.0)

        assert router.online
        assert [p["n"] for p in pub.event_calls] == [1, 2]
        assert len(pub.channel_calls) == 1
        kinds = [k for k in pub.calls if k in ("events", "channels")]
        assert kinds == ["events", "events", "channels"]  # events pumped first, fixed order
        assert list(spool.pending("events")) == []
        assert list(spool.pending("channels")) == []

    def test_events_replay_on_reconnect_precedes_channels(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(router_mod.random, "uniform", lambda _lo, hi: hi)
        pub = FakePublisher(connect_should_fail=True)
        router, _q, spool, _ = _router(tmp_path, publisher=pub)
        spool.append("events", 1, {"n": 1})
        spool.append("events", 2, {"n": 2})
        spool.append("channels", 1, {"seq": 1, "v": 1, "samples": []})

        router._tick(now=0.0)  # connect fails; nothing published, all still spooled
        assert not router.online
        assert pub.event_calls == [] and pub.channel_calls == []

        pub.connect_should_fail = False
        router._tick(now=2.0)  # backoff deadline reached: reconnects, replays

        assert router.online
        assert [p["n"] for p in pub.event_calls] == [1, 2]
        assert len(pub.channel_calls) == 1
        assert list(spool.pending("events")) == []
        assert list(spool.pending("channels")) == []

    def test_events_publish_error_skips_channels_pass_this_tick(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(router_mod.random, "uniform", lambda _lo, hi: hi)
        pub = FakePublisher()
        router, _q, spool, _ = _router(tmp_path, publisher=pub)
        spool.append("events", 1, {"n": 1})
        spool.append("channels", 1, {"seq": 1, "v": 1, "samples": []})
        pub.fail_next_event_publishes(1)

        router._tick(now=0.0)

        assert not router.online
        assert router.backoff == 2.0  # min(60, 1.0 * 2)
        assert pub.channel_calls == []  # channels pass not attempted this tick
        assert [seq for seq, _ in spool.pending("events")] == [1]  # not acked past the failure
        assert [seq for seq, _ in spool.pending("channels")] == [1]  # untouched


class TestStreamRouterHeartbeatPrune:
    def test_reconnect_prunes_heartbeat_backlog_without_touching_other_lanes(
        self, tmp_path: pathlib.Path
    ) -> None:
        router, _q, spool, _pub = _router(tmp_path)
        spool.append("heartbeat", 1, {"beat": 1})
        spool.append("heartbeat", 2, {"beat": 2})
        spool.append("heartbeat", 3, {"beat": 3})
        spool.append("events", 1, {"n": 1})
        spool.append("channels", 1, {"seq": 1, "v": 1, "samples": []})

        router._reconnect(now=0.0)

        assert router.online
        assert list(spool.pending("heartbeat")) == []
        stats = spool.stats()
        assert stats["heartbeat"].acked_seq == 3
        assert [seq for seq, _ in spool.pending("events")] == [1]  # untouched
        assert [seq for seq, _ in spool.pending("channels")] == [1]  # untouched

    def test_reconnect_creates_no_heartbeat_lane_dir_when_virgin(
        self, tmp_path: pathlib.Path
    ) -> None:
        router, _q, spool, _pub = _router(tmp_path)

        router._reconnect(now=0.0)

        assert router.online
        assert not (tmp_path / "spool" / "heartbeat").exists()

    def test_reconnect_tolerates_heartbeat_prune_failure(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        router, _q, spool, _pub = _router(tmp_path)
        spool.append("heartbeat", 1, {"beat": 1})

        def boom(lane: str, seq: int) -> None:
            raise RuntimeError("ack exploded")

        monkeypatch.setattr(spool, "ack", boom)

        with caplog.at_level(logging.WARNING):
            router._reconnect(now=0.0)

        assert router.online  # a prune failure must not fail the reconnect
        warnings_ = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("heartbeat" in r.getMessage().lower() for r in warnings_)


class TestTickUsesAppendNext:
    """Codex round 3 follow-up (PR #214, P1, comment 3924082774): the
    batch-flush path must go through `Spool.append_next()`, never a
    separate `next_seq()` + `append()` pair -- see `StreamRouter.run`'s and
    `Spool.append_next`'s docstrings for why that shape used to be able to
    kill the router thread outright.
    """

    def test_flushed_batch_uses_append_next_with_correctly_embedded_seq(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        router, q, spool, pub = _router(tmp_path)
        calls: list[str] = []
        original_next_seq = spool_mod.Spool.next_seq
        original_append = spool_mod.Spool.append
        original_append_next = spool_mod.Spool.append_next

        def spy_next_seq(self: Spool, lane: str) -> int:
            calls.append("next_seq")
            return original_next_seq(self, lane)

        def spy_append(self: Spool, lane: str, seq: int, payload: dict) -> None:
            calls.append("append")
            return original_append(self, lane, seq, payload)

        def spy_append_next(self: Spool, lane: str, build: object) -> int:
            calls.append("append_next")
            return original_append_next(self, lane, build)

        monkeypatch.setattr(spool_mod.Spool, "next_seq", spy_next_seq)
        monkeypatch.setattr(spool_mod.Spool, "append", spy_append)
        monkeypatch.setattr(spool_mod.Spool, "append_next", spy_append_next)

        q.put(("/imu", 1.0, {"x": 1.0}))
        router._tick(now=10.0)

        # The batch-flush path uses append_next exclusively -- never the old
        # two-call next_seq()+append() pair.
        assert calls == ["append_next"]
        # The embedded seq in the published payload is the atomically
        # allocated one.
        assert pub.channel_calls[0]["seq"] == 1
        # And it's what's actually durable on disk too: acked_seq reflects
        # append_next's write having advanced the watermark to 1.
        assert spool.stats()["channels"].acked_seq == 1

    def test_concurrent_exclusive_held_writer_no_longer_raises_during_tick(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Regression test: reproduces the exact scenario that used to kill
        the router thread. Investigation (Codex round 3 P1, comment
        3924082774) confirmed `_tick`'s old batch-flush loop
        (`next_seq()` then `append()`) was completely UNGUARDED -- only
        `PublishError` is caught, inside `_pump`, several lines below.  A
        `ValueError` from a stale-floor `append()` call propagated straight
        out of `_tick()` into `run()`'s broad `except Exception`, which
        treated it as a fatal `Spool`/`RouterCore` bug: logged it, set
        `_fatal_error`, and RETURNED -- ending the thread's loop for good.
        `alive` would go false and stay false; streaming would stay dead
        until the `FleetService` (and its `StreamRouter`) was rebuilt via a
        restart or a `stream_topics`/`stop_streams` call.

        With `append_next()`, the exact interleaving that used to trigger
        this -- a competing writer's `exclusive()`-held run landing between
        allocation and write -- can no longer land in a gap that no longer
        exists. This proves `_tick()` no longer raises at all when that
        happens, so `run()`'s fatal catch-all is never reached.
        """
        router, q, spool, pub = _router(tmp_path)
        competitor = Spool(tmp_path / "spool")  # a SEPARATE instance, same root

        q.put(("/imu", 1.0, {"x": 1.0}))

        # A competing writer -- e.g. a selftest run -- writes to the SAME
        # lane via an exclusive()-held append_next, exactly mirroring
        # `run_selftest`'s own pattern, before the router's own flush runs.
        with competitor.exclusive(timeout=1.0):
            competitor.append_next("channels", lambda seq: {"seq": seq, "who": "competitor"})

        router._tick(now=10.0)  # must not raise

        # _pump publishes everything pending in seq order: the competitor's
        # seq=1 (still unacked -- it's a legitimate write on the same real
        # spool) first, then the router's own batch, correctly allocated
        # seq=2 (not a stale/colliding value) and not raising along the way.
        assert [c["seq"] for c in pub.channel_calls] == [1, 2]
        assert list(spool.pending("channels")) == []


class TestStreamRouterThread:
    def test_stop_joins_promptly(self, tmp_path: pathlib.Path) -> None:
        router, _q, _spool, _pub = _router(tmp_path, flush_interval_s=1.0)
        router.start()
        time.sleep(0.05)

        start = time.monotonic()
        router.stop()
        elapsed = time.monotonic() - start

        assert not router.is_alive()
        assert elapsed < 2.0

    def test_stop_joins_promptly_mid_large_replay_backlog(self, tmp_path: pathlib.Path) -> None:
        # Regression for the normal-path violation: a large post-outage
        # backlog draining slowly must still let stop() honor its
        # join(timeout=5) bound, not just the connect()-blocking edge case.
        publish_delay_s = 0.05
        total_records = 40
        pub = FakePublisher(channel_publish_delay_s=publish_delay_s)
        router, _q, spool, _ = _router(tmp_path, publisher=pub)
        for seq in range(1, total_records + 1):
            spool.append("channels", seq, {"seq": seq, "v": 1, "samples": []})

        router.start()
        time.sleep(publish_delay_s * 3)  # a handful of records go out, nowhere near all 40

        start = time.monotonic()
        router.stop()
        elapsed = time.monotonic() - start

        assert not router.is_alive()
        assert elapsed < 5.0
        remaining = [seq for seq, _ in spool.pending("channels")]
        assert remaining  # stopped mid-backlog: work was left for next start
        assert len(remaining) < total_records
        # The unacked tail is a contiguous run up to total_records -- no gaps,
        # no out-of-order acks.
        assert remaining == list(range(remaining[0], total_records + 1))


class TestTickChunksOversizedFlush:
    def test_tick_spools_each_chunk_with_its_own_seq_in_order(self, tmp_path: pathlib.Path) -> None:
        # Codex review (3909414784): every chunk of a capped flush must get
        # its own seq and its own spool append within one tick, not just the
        # first chunk. connect_should_fail keeps _pump from acking anything,
        # so spool.pending stays the ground truth for what was written.
        core = RouterCore(
            [_chan(f"c{i}.x", f"/c{i}", ["x"], rate_hz=50.0) for i in range(5)],
            flush_interval_s=0.0,
            max_samples=2,
        )
        q = SampleQueue(maxsize=100)
        spool = Spool(tmp_path / "spool")
        pub = FakePublisher(connect_should_fail=True)
        router = StreamRouter(core, q, spool, pub, schema_payload={"v": 1, "channels": []})
        for i in range(5):
            q.put((f"/c{i}", float(i) * 0.01, {"x": float(i)}))

        router._tick(now=10.0)

        batches = list(spool.pending("channels"))
        seqs = [seq for seq, _ in batches]
        assert seqs == [1, 2, 3]  # ceil(5/2) chunks, in seq order
        sizes = [len(payload["samples"]) for _, payload in batches]
        assert sizes == [2, 2, 1] and all(n <= 2 for n in sizes)
        assert sum(sizes) == 5


class TestStreamRouterStopFlushesAcceptedSamples:
    def _start_and_let_initial_tick_pass(self, router: StreamRouter) -> None:
        """Start the router and wait past its first tick.

        `RouterCore._last_flush` starts at 0.0, and `run()` drives `_tick`
        with a real `time.time()` -- so the very first tick's
        `should_flush()` is unconditionally True (any real epoch timestamp
        minus 0.0 dwarfs `flush_interval_s`), flushing an (empty) batch and
        setting `_last_flush` to a real recent timestamp. Only after that
        can a *subsequent* sample reliably sit in `_pending` without
        crossing a long `flush_interval_s`'s boundary.
        """
        router.start()
        time.sleep(0.3)

    def test_stop_spools_samples_offered_but_below_flush_threshold(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Codex review (3906982911): stop() used to only set the stop event
        # and join -- it never forced the queue/core's already-accepted
        # samples into the spool first, so a sample the tap had accepted
        # (offer()'d into RouterCore._pending) but that hadn't yet crossed a
        # flush boundary was silently dropped on stop(). A long
        # flush_interval_s (10s) guarantees should_flush() would say "not
        # yet" on any tick that happened to run before stop() lands.
        router, q, spool, pub = _router(tmp_path, flush_interval_s=10.0)
        self._start_and_let_initial_tick_pass(router)

        q.put(("/imu", 1.0, {"x": 1.0}))
        deadline = time.monotonic() + 2.0
        while router._core.pending_count == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert router._core.pending_count == 1  # accepted by offer(), not yet flushed

        router.stop()

        assert list(spool.pending("channels"))  # the accepted sample was spooled, not lost
        batch = next(payload for _seq, payload in spool.pending("channels"))
        assert [s["v"] for s in batch["samples"]] == [1.0]

    def test_stop_on_an_idle_router_with_nothing_pending_is_a_clean_noop(
        self, tmp_path: pathlib.Path
    ) -> None:
        router, _q, spool, _pub = _router(tmp_path, flush_interval_s=10.0)
        self._start_and_let_initial_tick_pass(router)

        router.stop()  # must not raise even with nothing to flush

        assert list(spool.pending("channels")) == []

    def test_pause_discard_still_discards_after_stop_flushes_pending(
        self, tmp_path: pathlib.Path
    ) -> None:
        # pause(discard=True) is FleetService's job (it acks past the
        # channels lane's last written seq after stop()) -- this just
        # documents that stop()'s new flush-on-stop doesn't fight that: the
        # newly-spooled batch is still ack-able/discardable like any other.
        router, q, spool, _pub = _router(tmp_path, flush_interval_s=10.0)
        self._start_and_let_initial_tick_pass(router)
        q.put(("/imu", 1.0, {"x": 1.0}))
        deadline = time.monotonic() + 2.0
        while router._core.pending_count == 0 and time.monotonic() < deadline:
            time.sleep(0.01)

        router.stop()
        assert list(spool.pending("channels"))  # flushed on stop

        last_seq = spool.next_seq("channels") - 1
        spool.ack("channels", last_seq)
        assert list(spool.pending("channels")) == []  # discard still works


class TestStreamRouterStopResetsOnline:
    def test_stop_resets_online_to_false(self, tmp_path: pathlib.Path) -> None:
        # Codex review (3906982938): StreamRouter._online was never reset on
        # stop(), so FleetService.status() kept reporting online: true for a
        # router thread that had already cleanly stopped.
        router, q, _spool, pub = _router(tmp_path, flush_interval_s=0.01)
        router.start()
        q.put(("/imu", 1.0, {"x": 1.0}))
        deadline = time.monotonic() + 2.0
        while not router.online and time.monotonic() < deadline:
            time.sleep(0.01)
        assert router.online  # sanity: actually connected before stop()

        router.stop()

        assert router.online is False


class TestStreamRouterStopJoinTimeout:
    def test_stop_joins_with_timeout_longer_than_publish_wait(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Codex review (3906982943): stop()'s join(timeout=5) can't outlast a
        # 10s QoS-1 publish wait (wait_for_publish(timeout=10.0) inside
        # MqttPublisher.publish), so termination wasn't actually guaranteed
        # before a caller (e.g. pause()/resume()) proceeded. The join timeout
        # must exceed that 10s bound.
        router, _q, _spool, _pub = _router(tmp_path, flush_interval_s=1.0)

        join_calls: list[float | None] = []
        real_join = router.join

        def spy_join(timeout: float | None = None) -> None:
            join_calls.append(timeout)
            real_join(timeout)

        monkeypatch.setattr(router, "join", spy_join)

        router.start()
        router.stop()

        assert join_calls
        assert join_calls[0] is not None and join_calls[0] > 10.0

    def test_stop_logs_warning_when_thread_does_not_terminate(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        router, _q, _spool, _pub = _router(tmp_path, flush_interval_s=1.0)
        # Don't actually start the thread -- is_alive() is always False for a
        # never-started Thread, which is the wrong shape for this test. Fake
        # is_alive() to simulate a stuck thread that survives the join.
        monkeypatch.setattr(router, "is_alive", lambda: True)
        monkeypatch.setattr(router, "join", lambda timeout=None: None)

        with caplog.at_level(logging.WARNING):
            router.stop()

        warnings_ = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("did not terminate" in r.getMessage() for r in warnings_)


class TestStreamRouterDeathIsVisible:
    """A bug in core/spool (not a PublishError) must not die silently.

    run() wraps _tick in a broad except: log, record _fatal_error, exit the
    loop. `alive` (thread running AND no fatal error) and `last_error` make
    this visible to FleetService.status() instead of leaving a router that
    looks merely "not yet reconnected" forever.
    """

    def test_non_publish_error_kills_thread_and_is_visible(self, tmp_path: pathlib.Path) -> None:
        router, q, _spool, _pub = _router(tmp_path, flush_interval_s=1.0)

        def boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("core exploded")

        router._core.offer = boom  # type: ignore[method-assign]
        q.put(("/imu", 1.0, {"x": 1.0}))

        assert router.alive is False  # never started yet: not alive, but no error either
        assert router.last_error is None

        router.start()
        deadline = time.monotonic() + 2.0
        while router.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)

        assert not router.is_alive()
        assert router.alive is False
        assert router.last_error is not None
        assert "core exploded" in router.last_error

        # stop() on an already-dead thread must not raise (no exception escapes).
        router.stop()
        assert not router.is_alive()
