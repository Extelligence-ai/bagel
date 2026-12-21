"""Tests for the fleet event engine and its emitter thread (fleet step 8, Tasks 5+7).

The engine half is pure -- synthetic structs via `pa.struct`, no threads,
clock-injected via the `t`/`now` arguments the engine's methods take. The
emitter half (Task 7) runs the real `EventEmitter` thread against a real tmp
`Spool` and (where relevant) a real `ArtifactStore` -- no broker anywhere.
"""

import datetime
import decimal
import importlib
import pathlib
import sys
import time
import uuid
from collections import deque

import pyarrow as pa
import pytest

from bagel_mcp.pipeline import live
from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import StreamConfigError, events
from bagel_mcp.sink.publish.artifacts import ArtifactStore
from bagel_mcp.sink.publish.config import EventRule
from bagel_mcp.sink.publish.health import HealthInputs
from bagel_mcp.sink.publish.router import SampleQueue
from bagel_mcp.sink.publish.spool import Spool, SpoolFullError
from publish.conftest import _wait_until

IMU_STRUCT = pa.struct([("accel_x", pa.float64())])
BLOB_STRUCT = pa.struct([("accel_x", pa.float64()), ("note", pa.string())])

# The binding envelope's top-level key set (spec §7) -- pinned exactly, so an
# accidentally added or dropped top-level key fails loudly.
ENVELOPE_BASE_KEYS = {"v", "seq", "event_id", "name", "t_start", "t_end", "source_topic", "summary"}


def _rule(  # noqa: PLR0913 -- one field per EventRule window/predicate knob, kept explicit
    name: str = "hard_decel",
    topic: str = "imu",
    predicate: str = "imu['accel_x'] < -10",
    pre_seconds: float = 0.0,
    post_seconds: float = 0.0,
    debounce_seconds: float = 0.0,
    artifact: str | None = None,
) -> EventRule:
    return EventRule(
        name=name,
        topic=topic,
        predicate=predicate,
        pre_seconds=pre_seconds,
        post_seconds=post_seconds,
        debounce_seconds=debounce_seconds,
        artifact=artifact,
    )


def test_events_module_does_not_import_paho_or_cryptography_eagerly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """events.py must not drag paho or cryptography at import time.

    bagel_mcp.pipeline.live (duckdb/pyarrow) IS fine to import eagerly -- it's core,
    not an optional fleet dependency.
    """
    for name in [
        m
        for m in sys.modules
        if m == "paho"
        or m.startswith("paho.")
        or m == "cryptography"
        or m.startswith("cryptography.")
    ]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delitem(sys.modules, "bagel_mcp.sink.publish.events", raising=False)
    importlib.import_module("bagel_mcp.sink.publish.events")
    assert not any(
        m == "paho" or m.startswith("paho.") or m == "cryptography" or m.startswith("cryptography.")
        for m in sys.modules
    )


class TestBuildEventPayload:
    """The binding envelope shape (spec's summary.build)."""

    def _firing(self, **overrides: object) -> events.Firing:
        rule = overrides.pop("rule", None) or _rule(
            pre_seconds=2.0, post_seconds=2.0, debounce_seconds=1.0
        )
        defaults = dict(
            rule=rule,
            t_event=10.0,
            t_end=12.0,
            window=[(9.0, {"accel_x": -1.0}), (12.0, {"accel_x": -12.0})],
            suppressed=0,
        )
        defaults.update(overrides)
        return events.Firing(**defaults)

    def test_top_level_keys_exactly(self) -> None:
        firing = self._firing()
        payload = events.build_event_payload(firing, seq=1, event_id=str(uuid.uuid4()))
        assert set(payload) == ENVELOPE_BASE_KEYS

    def test_scalar_fields(self) -> None:
        firing = self._firing()
        event_id = str(uuid.uuid4())
        payload = events.build_event_payload(firing, seq=7, event_id=event_id)
        assert payload["v"] == 1
        assert payload["seq"] == 7
        assert payload["event_id"] == event_id
        uuid.UUID(payload["event_id"])  # parses as a UUID
        assert payload["name"] == "hard_decel"
        assert payload["t_start"] == 10.0
        assert payload["t_end"] == 12.0
        assert payload["source_topic"] == "imu"

    def test_summary_fields_and_no_suppressed_when_zero(self) -> None:
        firing = self._firing()
        payload = events.build_event_payload(firing, seq=1, event_id=str(uuid.uuid4()))
        summary = payload["summary"]
        assert summary["predicate"] == firing.rule.predicate
        assert summary["pre_seconds"] == 2.0
        assert summary["post_seconds"] == 2.0
        assert summary["debounce_seconds"] == 1.0
        assert summary["samples"] == 2
        assert "suppressed" not in summary
        assert "artifact_error" not in summary
        assert "build" not in summary
        assert "artifact" not in payload

    def test_suppressed_included_when_nonzero(self) -> None:
        firing = self._firing(suppressed=3)
        payload = events.build_event_payload(firing, seq=1, event_id=str(uuid.uuid4()))
        assert payload["summary"]["suppressed"] == 3

    def test_artifact_error_included_when_set(self) -> None:
        firing = self._firing()
        payload = events.build_event_payload(
            firing, seq=1, event_id=str(uuid.uuid4()), artifact_error="disk full"
        )
        assert payload["summary"]["artifact_error"] == "disk full"
        assert "artifact" not in payload

    def test_artifact_uri_produces_artifact_block(self) -> None:
        firing = self._firing()
        payload = events.build_event_payload(
            firing, seq=1, event_id=str(uuid.uuid4()), artifact_uri="file:///tmp/x.mcap"
        )
        assert payload["artifact"] == {"kind": "mcap", "uri": "file:///tmp/x.mcap"}
        # Exact top-level key-set pin for the artifact branch too (Task-5 F2):
        # the artifact key is the ONLY addition over the base envelope.
        assert set(payload) == ENVELOPE_BASE_KEYS | {"artifact"}

    def test_build_absent_when_provenance_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", None)
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)
        firing = self._firing()
        payload = events.build_event_payload(firing, seq=1, event_id=str(uuid.uuid4()))
        assert "build" not in payload["summary"]

    def test_build_present_when_provenance_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", "abc123")
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", "deadbeef")
        firing = self._firing()
        payload = events.build_event_payload(firing, seq=1, event_id=str(uuid.uuid4()))
        assert payload["summary"]["build"] == {"build_id": "abc123", "vcs_ref": "deadbeef"}


class TestValidatePredicates:
    def test_unknown_topic_raises_naming_topic_field(self) -> None:
        rules = [_rule(topic="nope")]
        with pytest.raises(StreamConfigError) as exc_info:
            events.validate_predicates(rules, {"imu": IMU_STRUCT})
        assert exc_info.value.field == "events[0].topic"
        assert "not subscribed" in str(exc_info.value).lower()

    def test_bad_sql_raises_naming_predicate_field(self) -> None:
        rules = [_rule(predicate="this is not :: valid sql (((")]
        with pytest.raises(StreamConfigError) as exc_info:
            events.validate_predicates(rules, {"imu": IMU_STRUCT})
        assert exc_info.value.field == "events[0].predicate"

    def test_unknown_column_raises_naming_predicate_field(self) -> None:
        rules = [_rule(predicate="imu['nope_field'] < -10")]
        with pytest.raises(StreamConfigError) as exc_info:
            events.validate_predicates(rules, {"imu": IMU_STRUCT})
        assert exc_info.value.field == "events[0].predicate"

    def test_valid_predicate_passes(self) -> None:
        rules = [_rule(predicate="imu['accel_x'] < -10")]
        assert events.validate_predicates(rules, {"imu": IMU_STRUCT}) is None

    def test_index_in_field_name_matches_rule_position(self) -> None:
        rules = [_rule(name="ok", predicate="imu['accel_x'] < -10"), _rule(topic="nope")]
        with pytest.raises(StreamConfigError) as exc_info:
            events.validate_predicates(rules, {"imu": IMU_STRUCT})
        assert exc_info.value.field == "events[1].topic"

    def test_fieldless_struct_raises_naming_topic_before_the_probe(self) -> None:
        """Task-5 F1: a fieldless struct poisons the shared duckdb connection
        one-shot, so the guard must fire BEFORE the probe ever reaches duckdb."""
        rules = [_rule(predicate="true")]
        with pytest.raises(StreamConfigError) as exc_info:
            events.validate_predicates(rules, {"imu": pa.struct([])})
        assert exc_info.value.field == "events[0].topic"
        assert "no fields" in str(exc_info.value)
        # The probe never ran, so the shared duckdb connection is still fine:
        # a normal validation right after must still succeed.
        assert events.validate_predicates([_rule()], {"imu": IMU_STRUCT}) is None

    def test_duplicate_names_rejected_naming_the_duplicate_index(self) -> None:
        """Codex review (P2, events.py:140): duplicate names would otherwise
        collapse into one shared `_RuleState` in `EventEngine.__init__`
        (shared debounce/suppression/window state across rules), so
        validation must reject them before the engine is ever built."""
        rules = [_rule(name="dup"), _rule(name="dup", topic="imu")]
        with pytest.raises(StreamConfigError) as exc_info:
            events.validate_predicates(rules, {"imu": IMU_STRUCT})
        assert exc_info.value.field == "events[1].name"
        assert "duplicate" in str(exc_info.value).lower()

    def test_unique_names_still_pass(self) -> None:
        rules = [_rule(name="a"), _rule(name="b")]
        assert events.validate_predicates(rules, {"imu": IMU_STRUCT}) is None


class TestEdgeAndWindows:
    def test_single_firing_after_post_window_with_correct_window_slice(self) -> None:
        rule = _rule(pre_seconds=2.0, post_seconds=2.0, debounce_seconds=1.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        stream = [
            (0.0, -1.0),  # older content, must be pruned from the eventual window
            (3.0, -1.0),
            (5.0, -12.0),  # rising edge
            (6.0, -12.0),  # still hit -- not a new edge
            (7.0, -1.0),  # releases the post window (5 + 2 == 7)
        ]
        all_firings: list[events.Firing] = []
        for t, accel in stream:
            all_firings.extend(engine.offer("imu", t, {"accel_x": accel}))

        assert len(all_firings) == 1
        firing = all_firings[0]
        assert firing.rule is rule
        assert firing.t_event == 5.0
        assert firing.t_end == 7.0
        assert [t for t, _ in firing.window] == [3.0, 5.0, 6.0, 7.0]

    def test_late_confirming_sample_does_not_extend_the_window_past_post_seconds(self) -> None:
        """Codex review (P1, events.py:201): the sample that RELEASES a
        pending event -- the first one `feed()` sees at or after
        `t_event + post_seconds` -- can arrive well after that boundary on a
        sparse/irregular topic. `t_end` must be the rule's configured
        boundary (`t_event + rule.post_seconds`), not that sample's own
        (possibly much later) timestamp -- otherwise the reported window
        duration and the captured samples both silently balloon to include
        everything up to whenever the confirming sample happened to arrive."""
        rule = _rule(pre_seconds=2.0, post_seconds=2.0, debounce_seconds=0.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        stream = [
            (3.0, -1.0),
            (5.0, -12.0),  # rising edge; post window ends at 5 + 2 == 7
            (8.0, -1.0),  # confirms/releases, but arrives a full second late
        ]
        all_firings: list[events.Firing] = []
        for t, accel in stream:
            all_firings.extend(engine.offer("imu", t, {"accel_x": accel}))

        assert len(all_firings) == 1
        firing = all_firings[0]
        assert firing.t_event == 5.0
        assert firing.t_end == 7.0  # the rule's boundary, not the late sample's t=8.0
        assert [t for t, _ in firing.window] == [3.0, 5.0]


class TestSparseTopicWindow:
    def test_late_releasing_sample_does_not_prune_the_pre_window(self) -> None:
        """PR #326 review (events.py:169): on a 0.1 Hz topic the releasing
        sample arrives ~10 s after the edge, beyond the ring's retention
        horizon measured from it. Pruning must not run before the window
        is sliced, or the pre-window samples vanish from the capture."""
        rule = _rule(pre_seconds=5.0, post_seconds=2.0)
        engine = _engine([rule])
        firings: list[events.Firing] = []
        for t, accel in [(100.0, -1.0), (104.0, -1.0), (105.0, -12.0), (115.0, -1.0)]:
            firings.extend(engine.offer("imu", t, {"accel_x": accel}))

        assert len(firings) == 1
        assert firings[0].t_event == 105.0
        assert firings[0].t_end == 107.0
        assert [t for t, _ in firings[0].window] == [100.0, 104.0, 105.0]


class TestRegressingTimestamps:
    """Codex review (P1, events.py:173): a source clock is not guaranteed
    monotonic (e.g. simulated time can reset across a log boundary).
    `LiveEventTrigger.feed` requires non-decreasing timestamps for its
    debounce/window arithmetic -- fed a regressing `t` raw, a genuine new
    edge could be silently discarded (debounce math going negative) rather
    than raising. `EventEngine.offer` must clamp what it feeds the trigger
    to a per-topic monotonic maximum, without ever raising and without
    dropping a real edge."""

    def test_regressing_sample_does_not_raise_and_edge_still_fires(self) -> None:
        rule = _rule(post_seconds=0.0, debounce_seconds=0.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        firings: list[events.Firing] = []
        firings.extend(engine.offer("imu", 10.0, {"accel_x": -12.0}))  # edge 1, fires @10
        firings.extend(engine.offer("imu", 11.0, {"accel_x": -1.0}))  # false, resets edge
        # Regresses behind the topic's last-seen t=11.0 -- must not raise,
        # and (being a genuine rising edge) must still be detected.
        firings.extend(engine.offer("imu", 9.0, {"accel_x": -12.0}))

        assert [f.t_event for f in firings] == [10.0, 11.0]
        # Monotonic: the trigger never saw time run backward.
        assert firings[1].t_event >= firings[0].t_event
        assert firings[1].t_end >= firings[1].t_event

    def test_regressing_non_edge_sample_produces_no_false_firing(self) -> None:
        rule = _rule(post_seconds=0.0, debounce_seconds=0.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        engine.offer("imu", 10.0, {"accel_x": -12.0})  # edge 1, fires @10
        # A regressing sample that is NOT a hit must fire nothing.
        firings = engine.offer("imu", 9.0, {"accel_x": -1.0})
        assert firings == []


class TestSourceClockReset:
    def test_edges_after_a_large_clock_reset_fire_in_the_new_time_base(self) -> None:
        """PR #326 review (events.py:171): a replay/sim restart moves source
        time back by far more than jitter. Clamping to the old high-water
        mark froze the trigger, so a later edge never released until the
        source caught back up. The topic restarts in the new time base."""
        rule = _rule(pre_seconds=1.0, post_seconds=2.0)
        engine = _engine([rule])
        firings: list[events.Firing] = []
        for t, accel in [(1000.0, -1.0), (1001.0, -1.0)]:
            firings.extend(engine.offer("imu", t, {"accel_x": accel}))
        # Source clock resets to ~0.
        for t, accel in [(0.0, -1.0), (1.0, -12.0), (2.0, -12.0), (3.0, -1.0)]:
            firings.extend(engine.offer("imu", t, {"accel_x": accel}))

        assert len(firings) == 1
        assert firings[0].t_event == 1.0
        assert firings[0].t_end == 3.0
        assert [t for t, _ in firings[0].window] == [0.0, 1.0, 2.0, 3.0]

    def test_pending_edge_is_flushed_against_the_old_ring_on_reset(self) -> None:
        rule = _rule(pre_seconds=1.0, post_seconds=5.0)
        engine = _engine([rule])
        assert engine.offer("imu", 999.0, {"accel_x": -1.0}) == []
        assert engine.offer("imu", 1000.0, {"accel_x": -12.0}) == []  # pending
        assert engine.offer("imu", 1001.0, {"accel_x": -12.0}) == []

        assert engine.offer("imu", 0.0, {"accel_x": -1.0}) == []  # held: reset or straggler?
        firings = engine.offer("imu", 0.5, {"accel_x": -1.0})  # confirms the reset
        assert len(firings) == 1
        assert firings[0].t_event == 1000.0
        assert firings[0].t_end == 1001.0
        assert [t for t, _ in firings[0].window] == [999.0, 1000.0, 1001.0]

    def test_suppression_window_carries_across_the_reset(self) -> None:
        rule = _rule()
        engine = _engine([rule], max_per_minute=1)
        assert len(engine.offer("imu", 1000.0, {"accel_x": -12.0})) == 1
        engine.offer("imu", 1001.0, {"accel_x": -1.0})
        # Reset by 1000 s: an edge 2 s after the previous one (in continuous
        # terms) is still inside the rolling minute and is suppressed.
        assert engine.offer("imu", 2.0, {"accel_x": -1.0}) == []
        assert engine.offer("imu", 3.0, {"accel_x": -12.0}) == []
        assert engine.counters()["suppressed"] == 1

    def test_widely_spaced_delayed_packets_do_not_flush_a_pending_capture(self) -> None:
        """Round-2 review: two far-behind packets 100 s apart are not reset
        evidence (they are not within the ring horizon of each other); the
        pending capture completes on the live clock."""
        rule = _rule(pre_seconds=1.0, post_seconds=5.0)
        engine = _engine([rule])
        engine.offer("imu", 999.0, {"accel_x": -1.0})
        assert engine.offer("imu", 1000.0, {"accel_x": -12.0}) == []
        assert engine.offer("imu", 1001.0, {"accel_x": -12.0}) == []
        assert engine.offer("imu", 100.0, {"accel_x": -1.0}) == []
        assert engine.offer("imu", 200.0, {"accel_x": -1.0}) == []
        firings = engine.offer("imu", 1005.0, {"accel_x": -1.0})
        assert [(f.t_event, f.t_end) for f in firings] == [(1000.0, 1005.0)]
        assert [t for t, _ in firings[0].window] == [999.0, 1000.0, 1001.0, 1005.0]

    def test_out_of_order_sample_after_a_reset_keeps_the_first_edge(self) -> None:
        """Round-2 review: the first post-reset sample (true) must not be
        replaced by an older out-of-order successor (false)."""
        engine = _engine([_rule()])
        engine.offer("imu", 1000.0, {"accel_x": -1.0})
        firings: list[events.Firing] = []
        for t, accel in [(1.1, -12.0), (1.0, -1.0), (2.0, -1.0)]:
            firings.extend(engine.offer("imu", t, {"accel_x": accel}))
        assert [f.t_event for f in firings] == [1.1]

    def test_still_true_predicate_fires_once_in_the_new_run(self) -> None:
        """Round-2 review (P3): after a genuine reset, a condition already true
        at the start of the new run is that run's own edge."""
        engine = _engine([_rule()])
        assert len(engine.offer("imu", 1000.0, {"accel_x": -12.0})) == 1
        engine.offer("imu", 1001.0, {"accel_x": -12.0})
        firings: list[events.Firing] = []
        for t in (0.0, 1.0, 2.0):
            firings.extend(engine.offer("imu", t, {"accel_x": -12.0}))
        assert [f.t_event for f in firings] == [0.0]

    def test_descending_delayed_packets_do_not_confirm_a_reset(self) -> None:
        """Round-3 review: only a consecutive, non-decreasing far-behind pair
        confirms; 101 then 100 is two delayed packets, not a new clock."""
        rule = _rule(pre_seconds=1.0, post_seconds=5.0)
        engine = _engine([rule])
        engine.offer("imu", 999.0, {"accel_x": -1.0})
        engine.offer("imu", 1000.0, {"accel_x": -12.0})
        engine.offer("imu", 1001.0, {"accel_x": -12.0})
        assert engine.offer("imu", 101.0, {"accel_x": -1.0}) == []
        assert engine.offer("imu", 100.0, {"accel_x": -1.0}) == []
        firings = engine.offer("imu", 1005.0, {"accel_x": -1.0})
        assert [(f.t_event, f.t_end) for f in firings] == [(1000.0, 1005.0)]

    def test_non_consecutive_delayed_packets_do_not_confirm_a_reset(self) -> None:
        rule = _rule(pre_seconds=1.0, post_seconds=5.0)
        engine = _engine([rule])
        engine.offer("imu", 999.0, {"accel_x": -1.0})
        engine.offer("imu", 1000.0, {"accel_x": -12.0})
        engine.offer("imu", 1001.0, {"accel_x": -12.0})
        for t in (100.0, 300.0, 101.0):
            assert engine.offer("imu", t, {"accel_x": -1.0}) == []
        firings = engine.offer("imu", 1005.0, {"accel_x": -1.0})
        assert [(f.t_event, f.t_end) for f in firings] == [(1000.0, 1005.0)]

    def test_held_samples_replay_in_source_time_order(self) -> None:
        """Round-3 review (P3): held samples replay by timestamp, so t_event
        is the earliest true sample, not the first to arrive."""
        engine = _engine([_rule()])
        engine.offer("imu", 1000.0, {"accel_x": -1.0})
        firings: list[events.Firing] = []
        for t, accel in [(2.0, -12.0), (1.0, -12.0), (3.0, -1.0)]:
            firings.extend(engine.offer("imu", t, {"accel_x": accel}))
        assert [f.t_event for f in firings] == [1.0]

    def test_single_straggler_does_not_reset_the_topic(self) -> None:
        """Review round 1: one very late packet on a live topic is not a
        clock reset. It must not flush pending edges, clear the ring, or
        disturb predicate state (a false new rising edge)."""
        rule = _rule(pre_seconds=1.0, post_seconds=5.0)
        engine = _engine([rule])
        engine.offer("imu", 999.0, {"accel_x": -1.0})
        assert engine.offer("imu", 1000.0, {"accel_x": -12.0}) == []  # pending edge
        assert engine.offer("imu", 10.0, {"accel_x": -1.0}) == []  # straggler
        assert engine.offer("imu", 1002.0, {"accel_x": -12.0}) == []  # still true: no new edge
        firings = engine.offer("imu", 1005.0, {"accel_x": -12.0})

        assert [f.t_event for f in firings] == [1000.0]
        assert firings[0].t_end == 1005.0
        assert [t for t, _ in firings[0].window] == [999.0, 1000.0, 1002.0, 1005.0]


class TestDebounce:
    def test_close_edges_coalesce_into_one_firing(self) -> None:
        rule = _rule(debounce_seconds=1.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        stream = [
            (0.0, -1.0),
            (0.2, -12.0),  # edge 1
            (0.3, -1.0),
            (0.7, -12.0),  # 0.5s after edge 1 -- coalesced
            (0.8, -1.0),
        ]
        firings: list[events.Firing] = []
        for t, accel in stream:
            firings.extend(engine.offer("imu", t, {"accel_x": accel}))
        assert [f.t_event for f in firings] == [0.2]

    def test_far_edges_produce_two_firings(self) -> None:
        rule = _rule(debounce_seconds=1.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        stream = [
            (0.0, -1.0),
            (0.2, -12.0),  # edge 1
            (0.3, -1.0),
            (2.3, -12.0),  # 2.1s after edge 1 -- separate event
            (2.4, -1.0),
        ]
        firings: list[events.Firing] = []
        for t, accel in stream:
            firings.extend(engine.offer("imu", t, {"accel_x": accel}))
        assert [f.t_event for f in firings] == [0.2, 2.3]


class TestSuppression:
    def test_max_per_minute_suppresses_excess_edges_and_reports_on_next_firing(self) -> None:
        rule = _rule()
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=2,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        edges = [1.0, 3.0, 5.0, 7.0, 9.0]
        firings: list[events.Firing] = []
        for t in edges:
            firings.extend(engine.offer("imu", t, {"accel_x": -12.0}))
            firings.extend(engine.offer("imu", t + 0.1, {"accel_x": -1.0}))

        assert [f.t_event for f in firings] == [1.0, 3.0]
        assert [f.suppressed for f in firings] == [0, 0]
        counters = engine.counters()
        assert counters["fired"] == 2
        assert counters["suppressed"] == 3

        # Wait past the trailing 60s window so both earlier firings age out.
        firings.extend(engine.offer("imu", 65.0, {"accel_x": -12.0}))
        assert len(firings) == 3
        assert firings[-1].t_event == 65.0
        assert firings[-1].suppressed == 3

        counters = engine.counters()
        assert counters["fired"] == 3
        assert counters["suppressed"] == 3


class TestSuppressedCountPreservedUntilAck:
    """Codex review (P2, events.py:249): `_release` used to zero
    `suppressed_since_last` unconditionally, before the caller (the
    emitter) ever attempted to durably spool the resulting `Firing`. If
    that append then failed, the count was already gone -- the NEXT
    successful event silently omitted losses the protocol promises to
    report since the previous delivered firing. `_release` now only
    *reads* the counter; a caller must explicitly `ack_suppressed()` once
    the append has actually succeeded."""

    def test_release_reports_but_does_not_clear_the_counter(self) -> None:
        rule = _rule(post_seconds=0.0, debounce_seconds=0.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=1,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        engine.offer("imu", 1.0, {"accel_x": -12.0})  # fires, suppressed=0
        engine.offer("imu", 2.0, {"accel_x": -1.0})
        engine.offer("imu", 3.0, {"accel_x": -12.0})  # gated -> suppressed_since_last=1
        engine.offer("imu", 4.0, {"accel_x": -1.0})
        firings = engine.offer("imu", 65.0, {"accel_x": -12.0})  # ages out t=1.0, fires again
        assert firings[0].suppressed == 1

        # The first release claimed the count, so a second release does not
        # report it again (round-3 review). The counter itself survives until
        # an ack: a caller that gives up on the first Firing hands the claim
        # back, and the NEXT release reports it.
        engine.offer("imu", 66.0, {"accel_x": -1.0})
        firings2 = engine.offer("imu", 127.0, {"accel_x": -12.0})  # ages out t=65.0
        assert firings2[0].suppressed == 0
        assert engine.suppressed_pending(rule.name) == 1
        engine.release_claim(rule.name, 1)
        engine.offer("imu", 128.0, {"accel_x": -1.0})
        firings3 = engine.offer("imu", 189.0, {"accel_x": -12.0})
        assert firings3[0].suppressed == 1

    def test_firings_released_together_claim_suppressions_in_release_order(self) -> None:
        """Round-3 review: edges at t=1 and t=3 released by one t=8 sample;
        the t=3 edge is gated, and its suppression belongs to the NEXT
        firing, not to the t=1 one released in the same batch."""
        rule = _rule(post_seconds=5.0)
        engine = _engine([rule], max_per_minute=1)
        engine.offer("imu", 1.0, {"accel_x": -12.0})
        engine.offer("imu", 2.0, {"accel_x": -1.0})
        engine.offer("imu", 3.0, {"accel_x": -12.0})
        engine.offer("imu", 4.0, {"accel_x": -1.0})
        firings = engine.offer("imu", 8.0, {"accel_x": -1.0})
        assert [(f.t_event, f.suppressed) for f in firings] == [(1.0, 0)]
        engine.offer("imu", 70.0, {"accel_x": -12.0})
        later = engine.offer("imu", 75.0, {"accel_x": -1.0})
        assert [(f.t_event, f.suppressed) for f in later] == [(70.0, 1)]

    def test_ack_suppressed_clears_only_the_acknowledged_amount(self) -> None:
        rule = _rule(post_seconds=0.0, debounce_seconds=0.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=1,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        engine.offer("imu", 1.0, {"accel_x": -12.0})
        engine.offer("imu", 2.0, {"accel_x": -1.0})
        engine.offer("imu", 3.0, {"accel_x": -12.0})  # gated -> suppressed_since_last=1
        engine.offer("imu", 4.0, {"accel_x": -1.0})
        firings = engine.offer("imu", 65.0, {"accel_x": -12.0})
        assert firings[0].suppressed == 1

        engine.ack_suppressed(rule.name, 1)

        engine.offer("imu", 66.0, {"accel_x": -1.0})
        firings2 = engine.offer("imu", 127.0, {"accel_x": -12.0})
        assert firings2[0].suppressed == 0  # cleared by the ack

    def test_ack_suppressed_unknown_rule_name_is_a_no_op(self) -> None:
        rule = _rule()
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        engine.ack_suppressed("nope", 1)  # must not raise


class TestRingBounds:
    def test_ring_max_samples_drops_oldest(self) -> None:
        rule = _rule(pre_seconds=100.0, post_seconds=0.0, debounce_seconds=0.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=3,
            ring_max_bytes=10_000_000,
        )
        firings: list[events.Firing] = []
        # Five no-hit samples first, ring cap 3 -> only the last 3 survive.
        for t in (1.0, 2.0, 3.0, 4.0, 5.0):
            engine.offer("imu", t, {"accel_x": -1.0})
        firings.extend(engine.offer("imu", 6.0, {"accel_x": -12.0}))  # rising edge, fires now

        assert len(firings) == 1
        window_times = [t for t, _ in firings[0].window]
        # Evicted samples at t=1..3 must not reappear; the ring never errors.
        assert 1.0 not in window_times
        assert 2.0 not in window_times

    def test_ring_max_bytes_drops_oldest(self) -> None:
        rule = _rule(
            topic="blob",
            predicate="blob['accel_x'] < -10",
            pre_seconds=100.0,
            post_seconds=0.0,
            debounce_seconds=0.0,
        )
        big_note = "x" * 1000
        engine = events.EventEngine(
            [rule],
            {"blob": BLOB_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=2_500,  # a couple of big samples' worth
        )
        for t in (1.0, 2.0, 3.0, 4.0, 5.0):
            engine.offer("blob", t, {"accel_x": -1.0, "note": big_note})
        firings = engine.offer("blob", 6.0, {"accel_x": -12.0, "note": big_note})

        assert len(firings) == 1
        window_times = [t for t, _ in firings[0].window]
        assert 1.0 not in window_times
        assert len(window_times) < 6  # never errors, just holds fewer samples than requested


# Tap values a source decoder can hand over that `json.dumps` refuses.
NON_JSON = {
    "raw": b"\x00\x01",
    "stamp": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
    "amount": decimal.Decimal("1.5"),
}


class TestRingNonJsonSamples:
    """Full review 10161ab4: `_append_to_ring` sized samples with a bare
    `json.dumps`, so one tap value that is not JSON-native raised out of
    `offer()` and killed the EventEmitter (events and health stop)."""

    def test_offer_accepts_non_json_values(self) -> None:
        engine = _engine([_rule(pre_seconds=10.0)])
        engine.offer("imu", 1.0, {"accel_x": -1.0, **NON_JSON})
        firings = engine.offer("imu", 2.0, {"accel_x": -12.0, **NON_JSON})

        assert len(firings) == 1
        assert [t for t, _ in firings[0].window] == [1.0, 2.0]

    def test_offer_accepts_a_circular_value(self) -> None:
        msg: dict = {"accel_x": -12.0}
        msg["self"] = msg
        assert len(_engine([_rule()]).offer("imu", 1.0, msg)) == 1

    def test_offer_accepts_a_value_whose_str_and_repr_raise(self) -> None:
        class Hostile:
            def __str__(self) -> str:
                raise RuntimeError("no str")

            def __repr__(self) -> str:
                raise RuntimeError("no repr")

        engine = _engine([_rule()])
        assert len(engine.offer("imu", 1.0, {"accel_x": -12.0, "h": Hostile()})) == 1

    def test_emitter_survives_non_json_values_and_spools_the_event(
        self, tmp_path: pathlib.Path
    ) -> None:
        emitter, queue, spool = _emitter(tmp_path, [_rule()])
        queue.put(("imu", 1.0, {"accel_x": -12.0, **NON_JSON}))
        emitter._tick(time.time())

        assert [p["name"] for _, p in _events_lane(spool)] == ["hard_decel"]


class TestRingCapBeforeSlice:
    def test_oversized_sample_is_evicted_before_an_immediate_firing_slices_it(self) -> None:
        """Review round 2: the byte cap must bound the capture even for a
        firing released by the oversized sample itself."""
        rule = _rule(topic="blob", predicate="blob['accel_x'] < -10")
        engine = events.EventEngine(
            [rule],
            {"blob": BLOB_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=200,
        )
        firings = engine.offer("blob", 1.0, {"accel_x": -12.0, "note": "x" * 1000})
        assert len(firings) == 1
        assert firings[0].window == []


class TestRingCapProtectsPendingCaptures:
    def test_out_of_window_sample_does_not_evict_a_pending_capture(self) -> None:
        """Round-2 review: with a one-sample ring, the releasing sample (out
        of the window) must not evict the edge the pending capture needs."""
        rule = _rule(post_seconds=2.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1,
            ring_max_bytes=10_000_000,
        )
        assert engine.offer("imu", 10.0, {"accel_x": -12.0}) == []
        firings = engine.offer("imu", 20.0, {"accel_x": -1.0})
        assert [(f.t_event, f.t_end) for f in firings] == [(10.0, 12.0)]
        assert [t for t, _ in firings[0].window] == [10.0]
        assert len(engine._rings["imu"]) == 1  # caps apply again after release

    def test_hard_cap_bounds_the_ring_and_marks_the_capture_truncated(self) -> None:
        """Round-3 review: if source time stalls while an edge is pending, the
        ring must not grow without bound. Past twice the cap the oldest
        pending samples go, and the capture says it was truncated."""
        rule = _rule(post_seconds=2.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=5,
            ring_max_bytes=10_000_000,
        )
        engine.offer("imu", 10.0, {"accel_x": -12.0})
        for _ in range(50):  # source time stalled at the edge
            assert engine.offer("imu", 10.0, {"accel_x": -12.0}) == []
            assert len(engine._rings["imu"]) <= 2 * 5
        firings = engine.offer("imu", 13.0, {"accel_x": -1.0})
        assert len(firings) == 1
        assert firings[0].truncated is True
        payload = events.build_event_payload(firings[0], seq=1, event_id="e")
        assert payload["summary"]["window_truncated"] is True

    def test_oversized_sample_outside_the_window_keeps_the_pending_capture(self) -> None:
        """Round-4 review (C1 repro): a sample over twice the byte cap used
        to evict the whole pending capture, then itself, and the event went
        out with samples=0 and no window_truncated. The capture now keeps its
        samples; the oversized one lies past t_end, so nothing in the window
        was lost."""
        rule = _rule(topic="blob", predicate="blob['accel_x'] < -10", post_seconds=2.0)
        engine = events.EventEngine(
            [rule],
            {"blob": BLOB_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=1000,
        )
        out = engine.offer("blob", 10.0, {"accel_x": -20.0, "note": ""})
        out += engine.offer("blob", 11.0, {"accel_x": 0.0, "note": ""})
        out += engine.offer("blob", 20.0, {"accel_x": 0.0, "note": "x" * 3000})
        assert [(f.t_event, len(f.window), f.truncated) for f in out] == [(10.0, 2, False)]

    def test_oversized_sample_inside_the_window_marks_it_truncated(self) -> None:
        rule = _rule(topic="blob", predicate="blob['accel_x'] < -10", post_seconds=2.0)
        engine = events.EventEngine(
            [rule],
            {"blob": BLOB_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=1000,
        )
        out = engine.offer("blob", 10.0, {"accel_x": -20.0, "note": ""})
        out += engine.offer("blob", 11.0, {"accel_x": 0.0, "note": "x" * 3000})
        out += engine.offer("blob", 13.0, {"accel_x": 0.0, "note": ""})
        assert [(f.t_event, [t for t, _ in f.window], f.truncated) for f in out] == [
            (10.0, [10.0], True)
        ]

    def test_rate_limited_truncated_edges_leave_no_marks_behind(self) -> None:
        """Round-5 review (leak repro): an edge marked truncated and then
        suppressed by the rate limit used to keep its mark forever. Marks are
        positional with the trigger's pending edges, so none outlive them."""
        rule = _rule(post_seconds=2.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=1,
            ring_max_samples=5,
            ring_max_bytes=10_000_000,
        )
        for i in range(2000):  # flapping predicate, windows always over the 2x cap
            engine.offer("imu", i * 0.01, {"accel_x": -20.0 if i % 2 else 0.0})
        state = engine._states[rule.name]
        assert engine.counters()["suppressed"] > 0
        assert len(state.pending_truncated) == len(state.trigger.pending) <= 300

    def test_pending_edges_with_the_same_timestamp_keep_separate_marks(self) -> None:
        """Round-5 review: two pending edges at clamped t=10 must each report
        their own truncation, not share one mark."""
        rule = _rule(topic="blob", predicate="blob['accel_x'] < -10", post_seconds=2.0)
        engine = events.EventEngine(
            [rule],
            {"blob": BLOB_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=1000,
        )
        engine.offer("blob", 10.0, {"accel_x": -20.0, "note": ""})  # edge 1 @10
        engine.offer("blob", 9.0, {"accel_x": 0.0, "note": ""})  # clamped to 10
        engine.offer("blob", 9.5, {"accel_x": -20.0, "note": ""})  # edge 2 @10 (clamped)
        assert engine._states[rule.name].trigger.pending == (10.0, 10.0)
        engine.offer("blob", 11.0, {"accel_x": 0.0, "note": "x" * 3000})  # dropped, in both
        out = engine.offer("blob", 13.0, {"accel_x": 0.0, "note": "x" * 3000})
        assert [(f.t_event, f.truncated) for f in out] == [(10.0, True), (10.0, True)]

    def test_untruncated_capture_has_no_truncated_key(self) -> None:
        rule = _rule(post_seconds=2.0)
        engine = _engine([rule])
        engine.offer("imu", 10.0, {"accel_x": -12.0})
        firings = engine.offer("imu", 13.0, {"accel_x": -1.0})
        assert firings[0].truncated is False
        payload = events.build_event_payload(firings[0], seq=1, event_id="e")
        assert "window_truncated" not in payload["summary"]


class TestPendingMarks:
    def test_marks_follow_edges_and_merge(self) -> None:
        marks = events._PendingMarks()
        marks.add(10.0, 2)  # two edges at the same timestamp
        marks.add(20.0, 1)
        marks.add(30.0, 1)
        marks.mark(20.0, 1.0, 1.0)  # windows [t_event - 1, t_event + 1]
        marks.mark(10.0, 1.0, 1.0)
        assert len(marks) == 4
        assert marks.take(2) == [True, True]
        assert marks.take(2) == [True, False]
        assert len(marks) == 0

    def test_stalled_clock_marking_is_not_quadratic(self) -> None:
        """Round-6 review: with every pending edge at one stalled timestamp,
        each eviction used to walk all of them. Count the key evaluations the
        bisections make instead of timing: logarithmic per mark, not linear."""
        calls = {"n": 0}
        real_bisect_left, real_bisect_right = events.bisect.bisect_left, events.bisect.bisect_right

        def counting(real):  # noqa: ANN001, ANN202 -- test shim
            def wrapped(a, x, lo=0, hi=None, *, key=None):  # noqa: ANN001, ANN202
                def counted_key(e):  # noqa: ANN001, ANN202
                    calls["n"] += 1
                    return key(e) if key is not None else e

                return real(a, x, lo, len(a) if hi is None else hi, key=counted_key)

            return wrapped

        marks = events._PendingMarks()
        n = 20_000
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(events.bisect, "bisect_left", counting(real_bisect_left))
            mp.setattr(events.bisect, "bisect_right", counting(real_bisect_right))
            for _ in range(n):
                marks.add(10.0, 1)
                marks.mark(10.0, 2.0, 2.0)
        assert marks.take(n) == [True] * n
        # ~3 bisections of <= log2(n)+1 steps each per mark; linear would be ~n^2.
        assert calls["n"] < n * 3 * 20

    def test_boundary_sample_is_marked_exactly_as_the_window_slices_it(self) -> None:
        """Round-7 review: 64.23 - 0.9 rounds to 63.330000000000005, so the
        capture excludes a sample at 63.33; the mark must agree (the old
        bound t + pre = 64.23 included it)."""
        marks = events._PendingMarks()
        marks.add(64.23, 1)
        marks.mark(63.33, 0.9, 0.0)
        assert 64.23 - 0.9 > 63.33  # the slice leaves this sample out
        assert marks.take(1) == [False]

        marks = events._PendingMarks()
        marks.add(64.23, 1)
        marks.mark(64.23 - 0.9, 0.9, 0.0)  # exactly the window start: kept and marked
        assert marks.take(1) == [True]

    def test_marks_match_the_window_test_on_random_floats(self) -> None:
        import random

        rng = random.Random(7)  # noqa: S311 -- deterministic test data
        for _ in range(500):
            pre, post = round(rng.uniform(0, 5), 1), round(rng.uniform(0, 5), 1)
            times = sorted(round(rng.uniform(0, 100), 2) for _ in range(20))
            marks = events._PendingMarks()
            for t_event in times:
                marks.add(t_event, 1)
            dropped = [round(rng.uniform(0, 100), 2) for _ in range(5)]
            for t in dropped:
                marks.mark(t, pre, post)
            expected = [any(te - pre <= t <= te + post for t in dropped) for te in times]
            assert marks.take(len(times)) == expected

    def test_compaction_keeps_ids_aligned(self) -> None:
        marks = events._PendingMarks()
        for i in range(300):
            marks.add(float(i), 1)
        marks.mark(250.0, 0.0, 0.0)
        assert marks.take(200) == [False] * 200  # compacts the mirror list
        assert marks.take(100) == [False] * 50 + [True] + [False] * 49

    def test_broken_invariant_is_logged_and_reset_not_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        rule = _rule(post_seconds=2.0)
        engine = _engine([rule])
        engine.offer("imu", 10.0, {"accel_x": -12.0})
        engine._states[rule.name].pending_truncated = events._PendingMarks()  # desynced
        firings = engine.offer("imu", 13.0, {"accel_x": -1.0})
        assert [(f.t_event, f.truncated) for f in firings] == [(10.0, False)]
        assert "truncation marks" in caplog.text


class TestPredicateRuntimeError:
    def test_error_on_one_sample_does_not_break_later_samples(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_evaluate = live.evaluate_predicate
        calls = {"n": 0}

        def fake_evaluate(*args: object, **kwargs: object) -> bool:
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("boom")
            return real_evaluate(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(live, "evaluate_predicate", fake_evaluate)

        rule = _rule()
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        # Call 1, 2: real, no hit. Call 3: forced error on what would be a hit
        # (treated as no-hit, no edge). Call 4: real, hit -> edge -> firing.
        assert engine.offer("imu", 0.0, {"accel_x": -1.0}) == []
        assert engine.offer("imu", 1.0, {"accel_x": -1.0}) == []
        assert engine.offer("imu", 2.0, {"accel_x": -12.0}) == []
        assert engine.counters()["predicate_errors"][rule.name] == 1

        firings = engine.offer("imu", 3.0, {"accel_x": -12.0})
        assert [f.t_event for f in firings] == [3.0]


class TestFlush:
    def test_pending_post_window_fires_on_flush_with_source_time_t_end(self) -> None:
        """PR #326 review (P3): flush's `t_end` stays in the source time base
        -- the newest buffered sample, capped at the rule's boundary -- never
        the wall clock, which for a sim/replay source is a different base."""
        rule = _rule(post_seconds=5.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        assert engine.offer("imu", 1.0, {"accel_x": -12.0}) == []  # edge, but not released yet
        assert engine.offer("imu", 3.0, {"accel_x": -12.0}) == []

        firings = engine.flush()
        assert len(firings) == 1
        assert firings[0].t_event == 1.0
        assert firings[0].t_end == 3.0
        assert [t for t, _ in firings[0].window] == [1.0, 3.0]

    def test_flush_still_applies_suppression_gate(self) -> None:
        rule = _rule(post_seconds=5.0)
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=0,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        engine.offer("imu", 1.0, {"accel_x": -12.0})
        firings = engine.flush()
        assert firings == []
        assert engine.counters()["suppressed"] == 1


class TestCounters:
    def test_counters_shape(self) -> None:
        rule = _rule()
        engine = events.EventEngine(
            [rule],
            {"imu": IMU_STRUCT},
            max_per_minute=100,
            ring_max_samples=1000,
            ring_max_bytes=10_000_000,
        )
        counters = engine.counters()
        assert set(counters) == {"fired", "suppressed", "predicate_errors", "last_event_at"}
        assert counters["fired"] == 0
        assert counters["suppressed"] == 0
        assert counters["predicate_errors"] == {rule.name: 0}
        assert counters["last_event_at"] is None

        engine.offer("imu", 1.0, {"accel_x": -12.0})
        counters = engine.counters()
        assert counters["fired"] == 1
        assert counters["last_event_at"] == 1.0


# -- Task 7: the EventEmitter thread ------------------------------------------------


def _canned_health_inputs() -> HealthInputs:
    """A minimal all-green HealthInputs for emitter tests (the closure seam)."""
    return HealthInputs(
        status={"online": True, "router_alive": True, "heartbeat_alive": True},
        topic_last_seen={},
        cert_expires_at=None,
        enrolled=False,
        disk_free_bytes=10 * 2**30,
        spool_cap_bytes=1_000_000,
        artifacts={},
        artifacts_cap_bytes=1_000_000,
        events_counters={
            "queue_depth": 0,
            "dropped": 0,
            "predicate_errors": 0,
            "fired": 0,
            "suppressed": 0,
        },
        uptime_s=1.0,
    )


class _Clock:
    """An injectable wall clock the test advances by assignment."""

    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _engine(
    rules: list[EventRule], structs: dict | None = None, *, max_per_minute: int = 100
) -> events.EventEngine:
    return events.EventEngine(
        rules,
        structs if structs is not None else {"imu": IMU_STRUCT},
        max_per_minute=max_per_minute,
        ring_max_samples=1000,
        ring_max_bytes=10_000_000,
    )


def _emitter(  # noqa: PLR0913 -- mirrors EventEmitter's own knob-per-collaborator signature
    tmp_path: pathlib.Path,
    rules: list[EventRule],
    structs: dict | None = None,
    artifact_store: object | None = None,
    health_interval_s: float = 3600.0,
    health_settle_s: float = 3600.0,
    now: object = time.time,
    health_inputs: object = _canned_health_inputs,
    max_per_minute: int = 100,
) -> tuple[events.EventEmitter, SampleQueue, Spool]:
    structs = structs if structs is not None else {"imu": IMU_STRUCT}
    queue = SampleQueue(1000)
    spool = Spool(tmp_path / "spool")
    emitter = events.EventEmitter(
        _engine(rules, structs, max_per_minute=max_per_minute),
        queue,
        spool,
        artifact_store=artifact_store,
        health_inputs=health_inputs,
        structs=structs,
        health_interval_s=health_interval_s,
        health_settle_s=health_settle_s,
        now=now,
    )
    return emitter, queue, spool


def _events_lane(spool: Spool) -> list[tuple[int, dict]]:
    return list(spool.pending("events"))


class TestEmitterDrainsAndAppends:
    def test_envelopes_reach_the_events_lane_with_monotonic_seqs(
        self, tmp_path: pathlib.Path
    ) -> None:
        emitter, queue, spool = _emitter(tmp_path, [_rule()])
        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))  # edge 1
            queue.put(("imu", 2.0, {"accel_x": -1.0}))
            queue.put(("imu", 3.0, {"accel_x": -12.0}))  # edge 2
            assert _wait_until(lambda: len(_events_lane(spool)) == 2)
        finally:
            emitter.stop()

        records = _events_lane(spool)
        assert [seq for seq, _ in records] == [1, 2]
        for (seq, payload), t_start in zip(records, (1.0, 3.0), strict=True):
            assert payload["seq"] == seq
            assert payload["name"] == "hard_decel"
            assert payload["source_topic"] == "imu"
            assert payload["t_start"] == t_start
            assert set(payload) == ENVELOPE_BASE_KEYS

    def test_status_counters_shape(self, tmp_path: pathlib.Path) -> None:
        emitter, _queue, _spool = _emitter(tmp_path, [_rule()])
        emitter.start()
        try:
            counters = emitter.status_counters()
            assert set(counters) == {
                "fired",
                "suppressed",
                "predicate_errors",
                "last_event_at",
                "queue_depth",
                "queue_dropped",
                "spool_failures",
                "health",
                "alive",
                "last_error",
            }
            assert set(counters["health"]) == {"last_report_at", "next_report_at"}
            assert counters["alive"] is True
            assert counters["last_error"] is None
        finally:
            emitter.stop()


class TestEmitterArtifacts:
    def test_artifact_rule_writes_mcap_sharing_the_envelopes_event_id(
        self, tmp_path: pathlib.Path
    ) -> None:
        store = ArtifactStore(tmp_path / "artifacts", max_bytes=10_000_000)
        emitter, queue, spool = _emitter(tmp_path, [_rule(artifact="mcap")], artifact_store=store)
        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
        finally:
            emitter.stop()

        payload = _events_lane(spool)[0][1]
        assert set(payload) == ENVELOPE_BASE_KEYS | {"artifact"}
        uri = payload["artifact"]["uri"]
        assert uri.startswith("file://")
        path = pathlib.Path(uri.removeprefix("file://"))
        assert path.exists()
        assert path.name == f"hard_decel-{payload['event_id']}.mcap"
        assert "artifact_error" not in payload["summary"]

    def test_store_returning_none_sets_budget_error_and_no_artifact_key(
        self, tmp_path: pathlib.Path
    ) -> None:
        store = ArtifactStore(tmp_path / "artifacts", max_bytes=1)  # everything over budget
        emitter, queue, spool = _emitter(tmp_path, [_rule(artifact="mcap")], artifact_store=store)
        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
        finally:
            emitter.stop()

        payload = _events_lane(spool)[0][1]
        assert set(payload) == ENVELOPE_BASE_KEYS  # the event ALWAYS goes out
        assert payload["summary"]["artifact_error"] == "artifact byte budget exceeded"

    def test_store_raising_sets_the_error_string_and_event_still_goes_out(
        self, tmp_path: pathlib.Path
    ) -> None:
        class _RaisingStore:
            def store(self, *args: object, **kwargs: object) -> pathlib.Path | None:
                raise ValueError("mcap writer exploded")

        emitter, queue, spool = _emitter(
            tmp_path, [_rule(artifact="mcap")], artifact_store=_RaisingStore()
        )
        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
            assert emitter.alive  # a store failure never kills the thread
        finally:
            emitter.stop()

        payload = _events_lane(spool)[0][1]
        assert set(payload) == ENVELOPE_BASE_KEYS
        assert payload["summary"]["artifact_error"] == "mcap writer exploded"

    def test_emit_sorts_an_unsorted_window_by_t_before_store(self, tmp_path: pathlib.Path) -> None:
        """Task-5 F3: out-of-order sources produce unsorted ring windows; MCAP
        readers assume chronological log time, so `_emit` sorts before storing."""

        class _RecordingStore:
            def __init__(self) -> None:
                self.calls: list[list[tuple[float, dict]]] = []

            def store(self, *args: object, **kwargs: object) -> pathlib.Path | None:
                self.calls.append(args[4])  # the samples list
                return None

        store = _RecordingStore()
        rule = _rule(pre_seconds=10.0, artifact="mcap")
        emitter, queue, spool = _emitter(tmp_path, [rule], artifact_store=store)
        emitter.start()
        try:
            queue.put(("imu", 2.0, {"accel_x": -1.0}))
            queue.put(("imu", 1.0, {"accel_x": -1.0}))  # out of order
            queue.put(("imu", 3.0, {"accel_x": -12.0}))  # edge, fires now
            assert _wait_until(lambda: bool(store.calls))
        finally:
            emitter.stop()

        assert [t for t, _ in store.calls[0]] == [1.0, 2.0, 3.0]


class TestEmitterStopAndFailures:
    def test_stop_fires_a_post_window_pending_event(self, tmp_path: pathlib.Path) -> None:
        emitter, queue, spool = _emitter(tmp_path, [_rule(post_seconds=5.0)])
        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))  # edge; post window never elapses
            assert _wait_until(lambda: emitter.status_counters()["queue_depth"] == 0)
            assert _events_lane(spool) == []
        finally:
            emitter.stop()  # final flush releases the pending edge, best-effort

        records = _events_lane(spool)
        assert len(records) == 1
        assert records[0][1]["t_start"] == 1.0

    def test_spool_append_failure_counts_and_thread_survives(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        emitter, queue, spool = _emitter(tmp_path, [_rule()])

        def boom(*args: object, **kwargs: object) -> None:
            raise SpoolFullError("disk full")

        monkeypatch.setattr(spool, "append_next", boom)
        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))
            assert _wait_until(lambda: emitter.status_counters()["spool_failures"] == 1)
            assert emitter.alive
        finally:
            monkeypatch.undo()
            emitter.stop()

    def test_event_whose_append_fails_is_retried_until_the_spool_accepts_it(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PR #326 review (events.py:458): a transient spool failure must
        not lose the event -- a predicate that stays true never produces a
        replacement edge. The firing is held and retried, counted once."""
        emitter, queue, spool = _emitter(tmp_path, [_rule()])
        real_append_next = spool.append_next
        state = {"fail": True, "attempts": 0}

        def flaky(lane: str, build: object) -> object:
            if state["fail"]:
                state["attempts"] += 1
                raise SpoolFullError("disk full")
            return real_append_next(lane, build)

        monkeypatch.setattr(spool, "append_next", flaky)
        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))
            queue.put(("imu", 2.0, {"accel_x": -12.0}))  # still true: no new edge
            assert _wait_until(lambda: state["attempts"] >= 3)  # retried on later ticks
            assert emitter.status_counters()["spool_failures"] == 1
            assert _events_lane(spool) == []

            state["fail"] = False
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
        finally:
            monkeypatch.undo()
            emitter.stop()

        assert _events_lane(spool)[0][1]["t_start"] == 1.0

    def test_held_firings_report_a_suppressed_count_once(self, tmp_path: pathlib.Path) -> None:
        """Review round 1: two Firings of one rule held across an outage must
        not both report (and both ack) the same suppressed edge."""
        rule = _rule()
        emitter, _queue, spool = _emitter(tmp_path, [rule], max_per_minute=1)
        engine = emitter._engine
        real_append_next = spool.append_next
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        for t, accel in [(1.0, -12.0), (2.0, -1.0), (3.0, -12.0), (4.0, -1.0)]:
            for firing in engine.offer("imu", t, {"accel_x": accel}):
                emitter._emit(firing)  # A fires, the 2nd edge is suppressed
        for t, accel in [(65.0, -12.0), (66.0, -1.0)]:
            for firing in engine.offer("imu", t, {"accel_x": accel}):
                emitter._emit(firing)  # B fires; A and B both held
        assert len(emitter._unspooled) == 2
        assert emitter.status_counters()["spool_failures"] == 2  # each stalled event counts

        spool.append_next = real_append_next
        emitter._retry_unspooled()
        payloads = [p for _, p in _events_lane(spool)]
        assert [p["t_start"] for p in payloads] == [1.0, 65.0]
        # Each suppressed edge is reported once, on the event released after it.
        assert [p["summary"].get("suppressed", 0) for p in payloads] == [0, 1]
        assert engine.suppressed_pending(rule.name) == 0

    def test_held_firing_keeps_only_its_sample_count_not_the_window(
        self, tmp_path: pathlib.Path
    ) -> None:
        emitter, _queue, spool = _emitter(tmp_path, [_rule(pre_seconds=5.0)])
        engine = emitter._engine
        real_append_next = spool.append_next
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        engine.offer("imu", 1.0, {"accel_x": -1.0})
        for firing in engine.offer("imu", 2.0, {"accel_x": -12.0}):
            emitter._emit(firing)
        assert emitter._unspooled[0].firing.window == []

        spool.append_next = real_append_next
        emitter._retry_unspooled()
        assert _events_lane(spool)[0][1]["summary"]["samples"] == 2

    def test_artifact_evicted_while_held_is_reported_as_an_error(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Review round 2: the envelope must not advertise an MCAP the store
        evicted while the event waited on the spool."""
        store = ArtifactStore(tmp_path / "artifacts", max_bytes=10 * 1024 * 1024)
        emitter, _queue, spool = _emitter(tmp_path, [_rule(artifact="mcap")], artifact_store=store)
        real_append_next = spool.append_next
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        for firing in emitter._engine.offer("imu", 1.0, {"accel_x": -12.0}):
            emitter._emit(firing)
        held = emitter._unspooled[0]
        assert held.artifact_path is not None and held.artifact_path.exists()
        held.artifact_path.unlink()  # evicted by later writes

        spool.append_next = real_append_next
        emitter._retry_unspooled()
        payload = _events_lane(spool)[0][1]
        assert "artifact" not in payload
        assert payload["summary"]["artifact_error"] == (
            "artifact evicted before the event was delivered"
        )

    def test_events_lost_at_stop_drop_their_artifacts(self, tmp_path: pathlib.Path) -> None:
        store = ArtifactStore(tmp_path / "artifacts", max_bytes=10 * 1024 * 1024)
        emitter, _queue, spool = _emitter(tmp_path, [_rule(artifact="mcap")], artifact_store=store)
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        for firing in emitter._engine.offer("imu", 1.0, {"accel_x": -12.0}):
            emitter._emit(firing)
        assert store.stats()["files"] == 1
        emitter._final_flush()
        assert store.stats()["files"] == 0

    def test_suppression_is_attributed_to_the_first_event_released_after_it(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Round-2 review: with A, B and C all held, a suppression after C's
        release must not be reported on C; it goes to the next event."""
        rule = _rule()
        emitter, _queue, spool = _emitter(tmp_path, [rule], max_per_minute=1)
        engine = emitter._engine
        real_append_next = spool.append_next
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))

        def feed(*samples: tuple[float, float]) -> None:
            for t, accel in samples:
                for firing in engine.offer("imu", t, {"accel_x": accel}):
                    emitter._emit(firing)

        feed((1.0, -12.0), (2.0, -1.0), (3.0, -12.0), (4.0, -1.0))  # A, suppressed@3
        feed((65.0, -12.0), (66.0, -1.0))  # B
        feed((127.0, -12.0), (128.0, -1.0), (129.0, -12.0), (130.0, -1.0))  # C, suppressed@129
        spool.append_next = real_append_next
        emitter._retry_unspooled()
        feed((200.0, -12.0), (201.0, -1.0))  # D
        payloads = [p for _, p in _events_lane(spool)]
        assert [p["t_start"] for p in payloads] == [1.0, 65.0, 127.0, 200.0]
        assert [p["summary"].get("suppressed", 0) for p in payloads] == [0, 1, 0, 1]

    def test_batch_released_firings_attribute_suppression_correctly_end_to_end(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Round-3 review: claims happen per Firing at release, not after
        the whole batch, so the emitter delivers each count once, in order."""
        rule = _rule(post_seconds=5.0)
        emitter, _queue, spool = _emitter(tmp_path, [rule], max_per_minute=1)
        engine = emitter._engine
        for t, accel in [(1.0, -12.0), (2.0, -1.0), (3.0, -12.0), (4.0, -1.0), (8.0, -1.0)]:
            for firing in engine.offer("imu", t, {"accel_x": accel}):
                emitter._emit(firing)
        for t, accel in [(70.0, -12.0), (75.0, -1.0)]:
            for firing in engine.offer("imu", t, {"accel_x": accel}):
                emitter._emit(firing)
        payloads = [p for _, p in _events_lane(spool)]
        assert [(p["t_start"], p["summary"].get("suppressed", 0)) for p in payloads] == [
            (1.0, 0),
            (70.0, 1),
        ]

    def test_dropped_held_event_passes_its_suppressed_count_to_a_survivor(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round-3 review: when overflow drops a held event that carried a
        suppressed count, a surviving held event of the rule delivers it."""
        rule = _rule()
        emitter, _queue, spool = _emitter(tmp_path, [rule], max_per_minute=1)
        monkeypatch.setattr(events, "MAX_UNSPOOLED_FIRINGS", 1)
        engine = emitter._engine
        real_append_next = spool.append_next
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))

        def feed(*samples: tuple[float, float]) -> None:
            for t, accel in samples:
                for firing in engine.offer("imu", t, {"accel_x": accel}):
                    emitter._emit(firing)

        feed((1.0, -12.0), (2.0, -1.0))  # A held (overflow pushes out nothing yet)
        spool.append_next = real_append_next
        emitter._retry_unspooled()  # A delivered
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        feed((3.0, -12.0), (4.0, -1.0))  # suppressed
        feed((65.0, -12.0), (66.0, -1.0))  # B held, carries 1
        feed((127.0, -12.0), (128.0, -1.0))  # C held; B overflows out
        assert [i.firing.t_event for i in emitter._unspooled] == [127.0]
        spool.append_next = real_append_next
        emitter._retry_unspooled()
        payloads = [p for _, p in _events_lane(spool)]
        assert [(p["t_start"], p["summary"].get("suppressed", 0)) for p in payloads] == [
            (1.0, 0),
            (127.0, 1),
        ]
        assert engine.suppressed_pending(rule.name) == 0

    def test_unbuildable_firing_hands_its_count_to_a_sibling_from_the_same_batch(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round-4 review (C2 repro): two firings of a rule released by one
        sample; the first carries a suppressed count and its payload cannot
        be built. The sibling from the same batch delivers that count now."""
        real_build = events.build_event_payload

        def flaky(firing: events.Firing, **kwargs: object) -> dict:
            if firing.suppressed > 0 and firing.t_event == 62.0:
                raise ValueError("unbuildable")
            return real_build(firing, **kwargs)

        monkeypatch.setattr(events, "build_event_payload", flaky)
        emitter, queue, spool = _emitter(tmp_path, [_rule(post_seconds=5.0)], max_per_minute=2)
        for t in (1, 2, 3, 62, 63):
            queue.put(("imu", float(t), {"accel_x": -20.0}))
            queue.put(("imu", t + 0.5, {"accel_x": 0.0}))
        queue.put(("imu", 80.0, {"accel_x": 0.0}))
        emitter._tick(time.time())
        delivered = [(p["t_start"], p["summary"].get("suppressed")) for _, p in _events_lane(spool)]
        assert delivered == [(1.0, None), (2.0, None), (63.0, 1)]
        assert emitter._engine.suppressed_pending("hard_decel") == 0

    def test_large_batch_at_shutdown_is_spooled_not_dropped(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round-5 review: the held-queue cap applies after a batch had its
        chance to append, so a healthy spool takes a batch larger than it."""
        monkeypatch.setattr(events, "MAX_UNSPOOLED_FIRINGS", 2)
        emitter, _queue, spool = _emitter(tmp_path, [_rule(post_seconds=100.0)])
        for i in range(5):
            emitter._emit_batch(emitter._engine.offer("imu", i * 2.0, {"accel_x": -12.0}))
            emitter._emit_batch(emitter._engine.offer("imu", i * 2.0 + 1, {"accel_x": 0.0}))
        assert _events_lane(spool) == []  # all five still waiting on their post window
        emitter._final_flush()  # one batch of five
        assert [p["t_start"] for _, p in _events_lane(spool)] == [0.0, 2.0, 4.0, 6.0, 8.0]

    def test_artifact_evicted_by_a_sibling_in_the_same_batch_is_reported(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Round-5 review: when a batch's second MCAP evicts the first before
        its envelope is appended, the first reports artifact_error."""
        probe = ArtifactStore(tmp_path / "probe", max_bytes=10 * 1024 * 1024)
        one = probe.store("p", "e", "imu", IMU_STRUCT, [(1.0, {"accel_x": -12.0})]).stat().st_size
        store = ArtifactStore(tmp_path / "artifacts", max_bytes=int(one * 1.5))
        emitter, _queue, spool = _emitter(
            tmp_path, [_rule(artifact="mcap", post_seconds=5.0)], artifact_store=store
        )
        engine = emitter._engine
        for t, accel in [(1.0, -12.0), (2.0, 0.0), (3.0, -12.0), (4.0, 0.0)]:
            emitter._emit_batch(engine.offer("imu", t, {"accel_x": accel}))
        emitter._emit_batch(engine.offer("imu", 20.0, {"accel_x": 0.0}))  # releases both
        first, second = (p for _, p in _events_lane(spool))
        assert "artifact" not in first
        assert first["summary"]["artifact_error"] == (
            "artifact evicted before the event was delivered"
        )
        assert second["artifact"]["kind"] == "mcap"

    def test_every_stalled_event_in_a_batch_counts_as_a_spool_failure(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Round-5 review (P3): a batch of three that stalls on a failing spool
        counts three, not just the head."""
        emitter, _queue, spool = _emitter(tmp_path, [_rule(post_seconds=5.0)])
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        engine = emitter._engine
        for t, accel in [(1.0, -12.0), (2.0, 0.0), (3.0, -12.0), (4.0, 0.0), (5.0, -12.0)]:
            emitter._emit_batch(engine.offer("imu", t, {"accel_x": accel}))
        emitter._emit_batch(engine.offer("imu", 20.0, {"accel_x": 0.0}))  # releases three
        assert len(emitter._unspooled) == 3
        assert emitter.status_counters()["spool_failures"] == 3

    def test_final_flush_hands_counts_back_to_the_engine(self, tmp_path: pathlib.Path) -> None:
        """Round-4 review (P3): events still held at stop are discarded one
        at a time, so their counts end with the engine, not bounced between
        items that are all being discarded."""
        rule = _rule()
        emitter, _queue, spool = _emitter(tmp_path, [rule], max_per_minute=1)
        engine = emitter._engine
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        for t, accel in [(1.0, -12.0), (2.0, -1.0), (3.0, -12.0), (4.0, -1.0)]:
            emitter._emit_batch(engine.offer("imu", t, {"accel_x": accel}))
        emitter._emit_batch(engine.offer("imu", 65.0, {"accel_x": -12.0}))
        assert engine._states[rule.name].claimed == 1
        emitter._final_flush()
        assert emitter._unspooled == deque()
        assert engine._states[rule.name].claimed == 0
        assert engine.suppressed_pending(rule.name) == 1

    def test_artifact_unlink_failure_on_overflow_does_not_kill_the_emitter(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round-2 review: removing an overflowed event's artifact can fail
        (read-only remount); the emitter must log and carry on."""
        store = ArtifactStore(tmp_path / "artifacts", max_bytes=10 * 1024 * 1024)
        emitter, _queue, spool = _emitter(tmp_path, [_rule(artifact="mcap")], artifact_store=store)
        monkeypatch.setattr(events, "MAX_UNSPOOLED_FIRINGS", 1)
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))

        real_unlink = pathlib.Path.unlink

        def readonly_unlink(self: pathlib.Path, missing_ok: bool = False) -> None:
            if self.suffix == ".mcap" and not self.name.startswith("."):  # stored artifacts only
                raise OSError(30, "Read-only file system")
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(pathlib.Path, "unlink", readonly_unlink)
        for t, accel in [(1.0, -12.0), (2.0, -1.0), (3.0, -12.0)]:
            for firing in emitter._engine.offer("imu", t, {"accel_x": accel}):
                emitter._emit(firing)  # the 2nd overflows the 1-slot queue
        assert len(emitter._unspooled) == 1
        assert emitter._unspooled[0].firing.t_event == 3.0
        assert store.stats()["files"] == 2  # the overflowed artifact could not be removed

    def test_unbuildable_event_is_dropped_not_retried_forever(self, tmp_path: pathlib.Path) -> None:
        """Review round 1: only spool write errors are retried; a payload
        that can never be built must not block every later event."""
        emitter, _queue, spool = _emitter(tmp_path, [_rule()])
        engine = emitter._engine
        real_append_next = spool.append_next
        calls = {"n": 0}

        def first_raises_value_error(lane: str, build: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("cannot serialize")
            return real_append_next(lane, build)

        spool.append_next = first_raises_value_error
        for t, accel in [(1.0, -12.0), (2.0, -1.0), (3.0, -12.0)]:
            for firing in engine.offer("imu", t, {"accel_x": accel}):
                emitter._emit(firing)
        assert emitter._unspooled == deque()
        assert [p["t_start"] for _, p in _events_lane(spool)] == [3.0]

    def test_final_flush_retries_held_events(self, tmp_path: pathlib.Path) -> None:
        """Review round 1: the spool may recover after the last failed tick;
        stop() must try the held events once more."""
        emitter, _queue, spool = _emitter(tmp_path, [_rule()])
        real_append_next = spool.append_next
        spool.append_next = lambda lane, build: (_ for _ in ()).throw(SpoolFullError("full"))
        for firing in emitter._engine.offer("imu", 1.0, {"accel_x": -12.0}):
            emitter._emit(firing)
        spool.append_next = real_append_next
        emitter._final_flush()
        assert len(_events_lane(spool)) == 1

    def test_fatal_tick_error_is_visible_via_alive_and_last_error(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        emitter, queue, _spool = _emitter(tmp_path, [_rule()])

        def boom(*args: object, **kwargs: object) -> list:
            raise RuntimeError("engine exploded")

        monkeypatch.setattr(emitter._engine, "offer", boom)
        emitter.start()
        queue.put(("imu", 1.0, {"accel_x": -12.0}))
        assert _wait_until(lambda: not emitter.is_alive())
        assert emitter.alive is False
        assert emitter.last_error is not None
        assert "engine exploded" in emitter.last_error
        emitter.stop()  # must not raise (no final flush after a fatal error)

    def test_final_flush_engine_error_is_caught_and_recorded_as_last_error(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rider (c): `_final_flush`'s broad try/except -- a failure INSIDE
        `engine.flush` (the final-flush-only call path, distinct from the
        `offer` fatal-tick path above) must not propagate out of `stop()`;
        it's logged and recorded via `last_error` instead."""
        emitter, queue, _spool = _emitter(tmp_path, [_rule()])
        emitter.start()
        try:

            def boom(*args: object, **kwargs: object) -> list:
                raise RuntimeError("flush exploded")

            monkeypatch.setattr(emitter._engine, "flush", boom)
        finally:
            emitter.stop()  # must not raise

        assert emitter.last_error is not None
        assert "flush exploded" in emitter.last_error


class TestEmitterSuppressedCountSurvivesAppendFailure:
    """End-to-end version of `TestSuppressedCountPreservedUntilAck`: a real
    spool append failure must not lose a firing's suppressed count."""

    def test_append_failure_preserves_suppressed_count_for_next_success(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rule = _rule(post_seconds=0.0, debounce_seconds=0.0)
        emitter, queue, spool = _emitter(tmp_path, [rule], max_per_minute=1)

        real_append_next = spool.append_next
        calls = {"n": 0}

        def flaky_append_next(lane: str, build: object) -> object:
            calls["n"] += 1
            if calls["n"] == 2:  # the SECOND append (the one carrying suppressed=1)
                raise SpoolFullError("disk full")
            return real_append_next(lane, build)

        monkeypatch.setattr(spool, "append_next", flaky_append_next)

        emitter.start()
        try:
            queue.put(("imu", 1.0, {"accel_x": -12.0}))  # Firing A: fires, suppressed=0
            queue.put(("imu", 2.0, {"accel_x": -1.0}))
            queue.put(("imu", 3.0, {"accel_x": -12.0}))  # gated -> suppressed_since_last=1
            queue.put(("imu", 4.0, {"accel_x": -1.0}))
            queue.put(("imu", 65.0, {"accel_x": -12.0}))  # Firing B: releases, append FAILS
            queue.put(("imu", 66.0, {"accel_x": -1.0}))
            assert _wait_until(lambda: emitter.status_counters()["spool_failures"] == 1)

            # Firing B is retried on the next tick (PR #326 review) and
            # delivered with the count it carried, which is then cleared.
            assert _wait_until(lambda: len(_events_lane(spool)) == 2)

            queue.put(("imu", 127.0, {"accel_x": -12.0}))  # Firing C
            queue.put(("imu", 128.0, {"accel_x": -1.0}))
            assert _wait_until(lambda: len(_events_lane(spool)) == 3)
        finally:
            monkeypatch.undo()
            emitter.stop()

        payloads = [p for _, p in _events_lane(spool)]
        assert [p["t_start"] for p in payloads] == [1.0, 65.0, 127.0]
        assert payloads[0]["summary"].get("suppressed", 0) == 0  # Firing A
        assert payloads[1]["summary"]["suppressed"] == 1  # Firing B, retried
        assert payloads[2]["summary"].get("suppressed", 0) == 0  # Firing C


class TestEmitterJoinTimeout:
    def test_stop_joins_with_a_12s_timeout(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rider (d): aligned with `StreamRouter.stop`'s own 12s join bound
        (Codex review, 3906982943) -- both threads can be blocked inside the
        same `MqttPublisher.publish`'s 10s QoS-1 `wait_for_publish` wait, so
        the join must outlast that."""
        emitter, _queue, _spool = _emitter(tmp_path, [_rule()])

        join_calls: list[float | None] = []
        real_join = emitter.join

        def spy_join(timeout: float | None = None) -> None:
            join_calls.append(timeout)
            real_join(timeout)

        monkeypatch.setattr(emitter, "join", spy_join)

        emitter.start()
        emitter.stop()

        assert join_calls
        assert join_calls[0] is not None and join_calls[0] > 10.0


class TestEmitterHealthSchedule:
    def test_settle_then_interval_schedule_with_an_injected_clock(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", None)
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)
        clock = _Clock(1000.0)
        emitter, _queue, spool = _emitter(
            tmp_path, [], structs={}, health_settle_s=0.0, health_interval_s=3600.0, now=clock
        )
        emitter.start()
        try:
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
            time.sleep(0.3)  # more ticks elapse; the schedule must not re-fire
            assert len(_events_lane(spool)) == 1

            clock.t = 1000.0 + 3600.0 + 1.0
            assert _wait_until(lambda: len(_events_lane(spool)) == 2)
        finally:
            emitter.stop()

        first, second = (payload for _, payload in _events_lane(spool))
        for payload in (first, second):
            assert payload["name"] == "health_report"
            assert payload["source_topic"] == "internal:health"
            assert set(payload) == ENVELOPE_BASE_KEYS
            assert set(payload["summary"]) == {"schema_rev", "source", "checks", "verdict"}
            uuid.UUID(payload["event_id"])
        assert first["t_start"] == 1000.0  # runtime start
        assert first["t_end"] == 1000.0
        assert second["t_start"] == first["t_end"]  # reports describe an interval
        assert second["t_end"] == 4601.0

    def test_forward_wall_clock_jump_sends_one_report_not_a_backlog(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PR #326 review: an RTC-less robot boots near 1970 and NTP later
        jumps the clock forward by decades. The schedule must re-anchor on
        the new time instead of emitting every missed interval back to back."""
        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", None)
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)
        clock = _Clock(10.0)
        emitter, _queue, spool = _emitter(
            tmp_path, [], structs={}, health_settle_s=0.0, health_interval_s=100.0, now=clock
        )
        emitter.start()
        try:
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
            clock.t = 1_800_000_000.0
            assert _wait_until(lambda: len(_events_lane(spool)) == 2)
            time.sleep(0.5)  # several more ticks at the same wall time
            assert len(_events_lane(spool)) == 2
            assert emitter.status_counters()["health"]["next_report_at"] == 1_800_000_100.0
        finally:
            emitter.stop()

    def test_backward_wall_clock_jump_does_not_postpone_reports(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", None)
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)
        clock = _Clock(1_800_000_000.0)
        emitter, _queue, spool = _emitter(
            tmp_path, [], structs={}, health_settle_s=0.0, health_interval_s=100.0, now=clock
        )
        emitter.start()
        try:
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
            clock.t = 10.0  # clock stepped back by decades
            assert _wait_until(
                lambda: emitter.status_counters()["health"]["next_report_at"] == 110.0
            )
            clock.t = 111.0
            assert _wait_until(lambda: len(_events_lane(spool)) == 2)
        finally:
            emitter.stop()
        second = _events_lane(spool)[1][1]
        assert second["t_start"] <= second["t_end"] == 111.0  # never a negative interval

    def test_summary_carries_build_when_provenance_set(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", "abc123")
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)
        clock = _Clock(1000.0)
        emitter, _queue, spool = _emitter(tmp_path, [], structs={}, health_settle_s=0.0, now=clock)
        emitter.start()
        try:
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
        finally:
            emitter.stop()
        summary = _events_lane(spool)[0][1]["summary"]
        assert set(summary) == {"schema_rev", "source", "checks", "verdict", "build"}
        assert summary["build"] == {"build_id": "abc123"}

    def test_failing_inputs_gatherer_skips_the_report_and_retries_next_interval(
        self, tmp_path: pathlib.Path
    ) -> None:
        state = {"fail": True}

        def flaky_inputs() -> HealthInputs:
            if state["fail"]:
                raise RuntimeError("gatherer exploded")
            return _canned_health_inputs()

        clock = _Clock(0.0)
        emitter, _queue, spool = _emitter(
            tmp_path,
            [],
            structs={},
            health_settle_s=0.0,
            health_interval_s=100.0,
            now=clock,
            health_inputs=flaky_inputs,
        )
        emitter.start()
        try:
            assert _wait_until(lambda: emitter.status_counters()["last_error"] is not None)
            assert emitter.alive  # never kills the thread
            assert _events_lane(spool) == []  # report skipped, not half-written

            state["fail"] = False
            clock.t = 101.0  # retried at the NEXT interval, not rescheduled early
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
            assert emitter.status_counters()["last_error"] is None
        finally:
            emitter.stop()

    def test_spool_append_failure_keeps_old_baseline_so_next_report_spans_full_period(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Codex review (P2, events.py:454): `_emit_health` used to commit
        `_health_prev`/`_last_report_at` before the append was even
        attempted. If that append then failed (spool full, transient disk
        error -- `_append_to_events_lane` swallows it), the NEXT delivered
        report computed its deltas from the undelivered report's snapshot
        and `t_start` skipped ahead too -- the missing interval's queue
        drops/evictions/reconnects were never reported. The baseline must
        only advance on a successful append, so the next report's
        `t_start`/`t_end` span BOTH periods."""
        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", None)
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)
        # health_settle_s > 0 so the FIRST (failing) report's `now` (1050.0)
        # differs from `_started_at` (1000.0) -- otherwise a buggy commit-
        # on-failure would coincidentally produce the same t_start as the
        # fix, and the test couldn't tell them apart.
        clock = _Clock(1000.0)
        emitter, _queue, spool = _emitter(
            tmp_path, [], structs={}, health_settle_s=50.0, health_interval_s=100.0, now=clock
        )

        real_append_next = spool.append_next
        calls = {"n": 0}

        def flaky_append_next(lane: str, build: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:  # the FIRST scheduled report's append fails
                raise SpoolFullError("disk full")
            return real_append_next(lane, build)

        monkeypatch.setattr(spool, "append_next", flaky_append_next)

        emitter.start()
        try:
            clock.t = 1050.0  # first scheduled report; its append fails
            assert _wait_until(lambda: emitter.status_counters()["spool_failures"] == 1)
            assert _events_lane(spool) == []  # the failed report was never recorded

            clock.t = 1150.0 + 1.0  # the next scheduled tick (settle + 2 intervals)
            assert _wait_until(lambda: len(_events_lane(spool)) == 1)
        finally:
            monkeypatch.undo()
            emitter.stop()

        payload = _events_lane(spool)[0][1]
        # t_start is still the runtime start (1000.0) -- NOT the failed
        # report's own `now` (1050.0) -- because `_last_report_at` was
        # never committed on failure, so this report's period covers the
        # full span since start, not just since the failed attempt.
        assert payload["t_start"] == 1000.0
        assert payload["t_end"] == 1151.0
