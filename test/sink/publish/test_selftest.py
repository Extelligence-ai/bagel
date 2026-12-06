"""Fleet selftest: conformance-checks the wire protocol without a robot (spec §8)."""

import importlib
import json
import os
import pathlib
import queue
import sys
import threading
import time
import uuid
from urllib.parse import urlparse

import pytest

from bagel_mcp.settings import settings
from bagel_mcp.sink.publish.publisher import PublishError
from bagel_mcp.sink.publish.spool import Spool
from publish.conftest import FakeLiveSessionWatch, FakePublisher

BROKER = os.environ.get("MQTT_TEST_BROKER")

REQUIRED_EVENT_KEYS = {
    "v",
    "seq",
    "event_id",
    "name",
    "t_start",
    "t_end",
    "source_topic",
    "summary",
}


def test_selftest_module_does_not_import_paho_or_cryptography_eagerly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in [
        m
        for m in sys.modules
        if m == "paho"
        or m.startswith("paho.")
        or m == "cryptography"
        or m.startswith("cryptography.")
    ]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.delitem(sys.modules, "bagel_mcp.sink.publish.selftest", raising=False)
    importlib.import_module("bagel_mcp.sink.publish.selftest")
    assert not any(
        m == "paho" or m.startswith("paho.") or m == "cryptography" or m.startswith("cryptography.")
        for m in sys.modules
    )


class TestRunSelftest:
    def test_happy_path_call_order_and_payloads(self, tmp_path: pathlib.Path) -> None:
        from bagel_mcp.sink.publish.selftest import SELFTEST_CHANNELS, run_selftest

        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")

        result = run_selftest(pub, spool, batches=5, interval_s=0.0, now=lambda: 1000.0)

        # -- call order: connect, the START live-session probe (Codex
        # round 3 follow-up, P1, comment 3927287968), the ONGOING watch
        # opening right after it (comment 3927287968's own follow-up --
        # kept open for the whole run so a live service resuming mid-run
        # is still caught), schema, then 5 channel batches, then
        # heartbeat, then one event, then close last.
        assert pub.calls == [
            "connect",
            "live_session_probe",
            "watch_open",
            "schema",
        ] + ["channels"] * 5 + [
            "heartbeat",
            "events",
            "close",
        ]
        assert pub._watch is not None
        assert pub._watch.stop_calls == 1

        # -- schema payload is the fixed four-channel conformance schema.
        assert pub.schema_calls == [{"v": 1, "channels": SELFTEST_CHANNELS}]

        # -- batches: strictly monotonic seqs, deterministic values.
        seqs = [batch["seq"] for batch in pub.channel_calls]
        assert seqs == sorted(seqs)
        assert len(set(seqs)) == len(seqs)
        for i, batch in enumerate(pub.channel_calls):
            assert batch["v"] == 1
            assert batch["t_batch"] == 1000.0
            assert batch["samples"] == [
                {"c": "selftest.number", "t": 1000.0, "v": float(i)},
                {"c": "selftest.bool", "t": 1000.0, "v": i % 2 == 0},
                {"c": "selftest.string", "t": 1000.0, "v": f"selftest-{i}"},
                {
                    "c": "selftest.geo",
                    "t": 1000.0,
                    "v": {"lat": 52.0 + i * 0.001, "lon": 13.0 + i * 0.001},
                },
            ]

        # -- one retained heartbeat, with spool.evicted present.
        assert len(pub.heartbeat_calls) == 1
        assert "evicted" in pub.heartbeat_calls[0]["spool"]

        # -- one events payload with every §3 required key.
        assert len(pub.event_calls) == 1
        assert REQUIRED_EVENT_KEYS <= set(pub.event_calls[0])
        assert pub.event_calls[0]["name"] == "selftest"

        # -- close last, spool left with zero pending on both lanes (acks ran).
        assert pub.close_calls == 1
        assert list(spool.pending("channels")) == []
        assert list(spool.pending("events")) == []

        # -- return summary.
        assert result["channels"] == 4
        assert result["batches"] == 5
        assert result["heartbeat"] == 1
        assert result["events"] == 1
        assert result["channels_seq"] == [seqs[0], seqs[-1]]
        assert result["events_seq"] == pub.event_calls[0]["seq"]

        # -- "samples" counts what was actually published, not a formula:
        # pin it against the real per-batch sample counts captured on the
        # FakePublisher, not just the expected 5*4 total.
        total_captured_samples = sum(len(batch["samples"]) for batch in pub.channel_calls)
        assert result["samples"] == 5 * 4
        assert result["samples"] == total_captured_samples

    def test_cleanup_on_failure_acks_past_last_appended_seq(self, tmp_path: pathlib.Path) -> None:
        from bagel_mcp.sink.publish.selftest import run_selftest

        pub = FakePublisher(fail_at_channel_call=3)
        spool = Spool(tmp_path / "spool")

        with pytest.raises(PublishError):
            run_selftest(pub, spool, batches=5, interval_s=0.0)

        # Batches 1-2 fully acked already; batch 3's append must be cleaned
        # up (acked away) too -- nothing lingers for the real service.
        assert list(spool.pending("channels")) == []
        assert list(spool.pending("events")) == []
        # Never reached the heartbeat/events/close steps.
        assert pub.heartbeat_calls == []
        assert pub.event_calls == []
        assert pub.close_calls == 0

    @pytest.mark.parametrize("lane", ["channels", "events"])
    def test_ctrl_c_mid_run_still_acks_the_fixture_away(
        self, tmp_path: pathlib.Path, lane: str
    ) -> None:
        """Full review 10161ab4: cleanup caught only `Exception`, so a Ctrl-C
        after an append but before its ack left the synthetic record in the
        real spool, later replayed by the service as robot telemetry."""
        from bagel_mcp.sink.publish.selftest import run_selftest

        pub = FakePublisher()
        method = "publish_channels" if lane == "channels" else "publish_event"

        def interrupted(_payload: dict) -> None:
            raise KeyboardInterrupt

        setattr(pub, method, interrupted)
        spool = Spool(tmp_path / "spool")

        with pytest.raises(KeyboardInterrupt):
            run_selftest(pub, spool, batches=2, interval_s=0.0)

        assert list(spool.pending("channels")) == []
        assert list(spool.pending("events")) == []

    @pytest.mark.parametrize("lane", ["channels", "events"])
    def test_ctrl_c_right_after_the_write_still_acks_the_fixture_away(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, lane: str
    ) -> None:
        """Review round 1: an interrupt after `append_next` wrote the record
        but before its seq reached the cleanup bookkeeping leaked it."""
        from bagel_mcp.sink.publish.selftest import run_selftest

        spool = Spool(tmp_path / "spool")
        real_append_next = spool.append_next

        def write_then_interrupt(target: str, build: object) -> int:
            real_append_next(target, build)
            if target == lane:
                raise KeyboardInterrupt
            return spool.next_seq(target) - 1

        monkeypatch.setattr(spool, "append_next", write_then_interrupt)

        with pytest.raises(KeyboardInterrupt):
            run_selftest(FakePublisher(), spool, batches=2, interval_s=0.0)

        assert list(spool.pending("channels")) == []
        assert list(spool.pending("events")) == []

    def test_seqs_continue_from_preseeded_spool(self, tmp_path: pathlib.Path) -> None:
        from bagel_mcp.sink.publish.selftest import run_selftest

        spool = Spool(tmp_path / "spool")
        spool.append("channels", 1, {"pre": 1})
        spool.append("channels", 2, {"pre": 2})
        spool.ack("channels", 2)

        pub = FakePublisher()
        run_selftest(pub, spool, batches=2, interval_s=0.0)

        assert [b["seq"] for b in pub.channel_calls] == [3, 4]

    def test_pending_channels_backlog_refuses_before_any_side_effect(
        self, tmp_path: pathlib.Path
    ) -> None:
        """C1 (critical): a paused service's queued-but-unsent channels backlog
        must never be silently advanced-past by the selftest's own acks."""
        from bagel_mcp.sink.publish.selftest import SelftestPreconditionError, run_selftest

        spool = Spool(tmp_path / "spool")
        spool.append("channels", 1, {"pre": 1})  # pending: never acked

        pub = FakePublisher()

        with pytest.raises(SelftestPreconditionError, match="channels"):
            run_selftest(pub, spool, batches=2, interval_s=0.0)

        # Nothing appended/acked/connected -- the precondition check runs
        # before any side effect.
        assert pub.calls == []
        assert list(spool.pending("channels")) == [(1, {"pre": 1})]
        assert list(spool.pending("events")) == []

    def test_pending_events_backlog_refuses_before_any_side_effect(
        self, tmp_path: pathlib.Path
    ) -> None:
        """C1 (critical): same ruling for the events lane."""
        from bagel_mcp.sink.publish.selftest import SelftestPreconditionError, run_selftest

        spool = Spool(tmp_path / "spool")
        spool.append("events", 1, {"pre": 1})  # pending: never acked

        pub = FakePublisher()

        with pytest.raises(SelftestPreconditionError, match="events"):
            run_selftest(pub, spool, batches=2, interval_s=0.0)

        assert pub.calls == []
        assert list(spool.pending("channels")) == []
        assert list(spool.pending("events")) == [(1, {"pre": 1})]

    def test_empty_lanes_runs_without_a_precondition_error(self, tmp_path: pathlib.Path) -> None:
        """C1: the precondition check must not false-positive on a fresh/fully-
        acked spool -- the common case."""
        from bagel_mcp.sink.publish.selftest import run_selftest

        spool = Spool(tmp_path / "spool")
        pub = FakePublisher()

        result = run_selftest(pub, spool, batches=1, interval_s=0.0)

        assert result["batches"] == 1

    def test_event_summary_includes_build_when_provenance_set(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bagel_mcp.settings import settings
        from bagel_mcp.sink.publish.selftest import run_selftest

        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", "abc123")
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", "v2.2.3")

        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")

        run_selftest(pub, spool, batches=1, interval_s=0.0)

        assert len(pub.event_calls) == 1
        event = pub.event_calls[0]
        assert "build" in event["summary"]
        assert event["summary"]["build"] == {"build_id": "abc123", "vcs_ref": "v2.2.3"}
        # Heartbeat also gets build via build_heartbeat
        assert len(pub.heartbeat_calls) == 1
        assert "build" in pub.heartbeat_calls[0]

    def test_event_summary_omits_build_when_provenance_unset(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bagel_mcp.settings import settings
        from bagel_mcp.sink.publish.selftest import run_selftest

        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", None)
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)

        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")

        run_selftest(pub, spool, batches=1, interval_s=0.0)

        assert len(pub.event_calls) == 1
        event = pub.event_calls[0]
        assert "build" not in event["summary"]
        # Heartbeat also has no build
        assert len(pub.heartbeat_calls) == 1
        assert "build" not in pub.heartbeat_calls[0]

    def test_event_summary_existing_keys_still_present_with_build(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bagel_mcp.settings import settings
        from bagel_mcp.sink.publish.selftest import run_selftest

        monkeypatch.setattr(settings, "BAGEL_BUILD_ID", "abc123")
        monkeypatch.setattr(settings, "BAGEL_VCS_REF", None)

        pub = FakePublisher()
        spool = Spool(tmp_path / "spool")

        run_selftest(pub, spool, batches=1, interval_s=0.0)

        assert len(pub.event_calls) == 1
        event = pub.event_calls[0]
        # Verify existing keys are still there
        assert event["summary"]["kind"] == "selftest"
        assert event["summary"]["batches"] == 1
        # And build is added
        assert "build" in event["summary"]


class TestRefusesWhileLiveSessionConnected:
    """Codex round 3 follow-up (PR #214, P1, comment 3927287968): even
    non-retained (round 8) and even under a distinct client id (round 6),
    the selftest's fixture schema still reaches a CONNECTED live
    subscriber as a schema update -- the only structural fix is to never
    publish at all while a live session exists. Detection: a bounded probe
    for a retained heartbeat right after connect(), before any publish.
    """

    def test_retained_online_true_refuses_before_any_publish(self, tmp_path: pathlib.Path) -> None:
        from bagel_mcp.sink.publish.selftest import SelftestPreconditionError, run_selftest

        spool = Spool(tmp_path / "spool")
        pub = FakePublisher(live_session_beat={"v": 1, "online": True})

        with pytest.raises(SelftestPreconditionError, match="live fleet session"):
            run_selftest(pub, spool, batches=2, interval_s=0.0)

        # Refused right after connect + the probe -- the connection is torn
        # down silently (never close(), which would publish a clean-stop
        # beat and could itself mislead a live watcher), and nothing
        # published, no spool side effect, no residue.
        assert pub.calls == ["connect", "live_session_probe", "disconnect_without_publishing"]
        assert pub.disconnect_without_publishing_calls == 1
        assert pub.schema_calls == []
        assert pub.channel_calls == []
        assert pub.heartbeat_calls == []
        assert pub.event_calls == []
        assert pub.close_calls == 0
        assert list(spool.pending("channels")) == []
        assert list(spool.pending("events")) == []

    def test_retained_online_false_proceeds(self, tmp_path: pathlib.Path) -> None:
        """A paused/stopped service (or an unclean disconnect's last-will)
        retains `online: False` -- not a live session, must proceed."""
        from bagel_mcp.sink.publish.selftest import run_selftest

        spool = Spool(tmp_path / "spool")
        pub = FakePublisher(live_session_beat={"v": 1, "online": False, "reason": "stopped"})

        result = run_selftest(pub, spool, batches=1, interval_s=0.0)

        assert result["batches"] == 1
        assert pub.calls[:4] == ["connect", "live_session_probe", "watch_open", "schema"]

    def test_no_retained_beat_proceeds(self, tmp_path: pathlib.Path) -> None:
        """A fresh robot/broker with nothing retained yet -- must proceed,
        not be treated as "unknown, refuse to be safe"."""
        from bagel_mcp.sink.publish.selftest import run_selftest

        spool = Spool(tmp_path / "spool")
        pub = FakePublisher(live_session_beat=None)

        result = run_selftest(pub, spool, batches=1, interval_s=0.0)

        assert result["batches"] == 1
        assert pub.live_session_probe_calls == 1

    def test_publisher_without_the_probe_capability_proceeds(self, tmp_path: pathlib.Path) -> None:
        """A `Publisher` implementation that doesn't offer
        `wait_for_retained_heartbeat` (not part of the ABC) must not break
        -- the check is skipped entirely, matching pre-round-9 behavior."""
        from bagel_mcp.sink.publish.selftest import run_selftest

        class BareFakePublisher(FakePublisher):
            wait_for_retained_heartbeat = None  # type: ignore[assignment]

        spool = Spool(tmp_path / "spool")
        pub = BareFakePublisher()

        result = run_selftest(pub, spool, batches=1, interval_s=0.0)

        assert result["batches"] == 1


class TestRefusesWhileLiveSessionConnectsMidRun:
    """Codex round 3 follow-up (PR #214, P1, comment 3927287968's own
    follow-up): the original live-session refusal probe only checked the
    heartbeat topic's state right after `connect()`, at the START of the
    run -- a live `FleetService` that RESUMES partway through a (multi-
    batch, `interval_s`-spaced) selftest run reopens the exact same
    schema-pollution window. The fix keeps the heartbeat subscription open
    for the whole run and checks it between batches and before the
    heartbeat/event publishes, aborting the instant a live beat is seen."""

    def test_online_true_beat_after_batch_two_aborts_before_batch_three(
        self, tmp_path: pathlib.Path
    ) -> None:
        from bagel_mcp.sink.publish.selftest import SelftestPreconditionError, run_selftest

        spool = Spool(tmp_path / "spool")
        pub = FakePublisher(live_session_beat_after_batch=2)

        with pytest.raises(SelftestPreconditionError, match="live fleet session"):
            run_selftest(pub, spool, batches=5, interval_s=0.0)

        # Batches 1-2 published (and immediately acked, per the existing
        # per-batch ack order) before the mid-run beat was seen; batch 3
        # never attempted, and nothing past it (heartbeat/events/close) was
        # ever reached.
        assert len(pub.channel_calls) == 2
        assert pub.heartbeat_calls == []
        assert pub.event_calls == []
        assert pub.close_calls == 0

        # Same silent-teardown contract as the START-only refusal: no
        # close-beat, connection torn down via disconnect_without_publishing.
        assert pub.disconnect_without_publishing_calls == 1

        # Both lanes end zero-pending -- the two successful batches were
        # already acked in-loop; the events lane was never touched.
        assert list(spool.pending("channels")) == []
        assert list(spool.pending("events")) == []

    def test_session_detected_before_schema_publish_aborts_without_publishing_schema(
        self, tmp_path: pathlib.Path
    ) -> None:
        """PR #326 review (selftest.py:420): a live service that resumes
        after the start probe but before the schema publish is already seen
        by the watch -- the fixture schema must not overwrite the schema its
        connected consumer is using."""
        from bagel_mcp.sink.publish.selftest import SelftestPreconditionError, run_selftest

        class ResumedBeforeSchemaPublisher(FakePublisher):
            def watch_live_session(self) -> FakeLiveSessionWatch:
                watch = super().watch_live_session()
                watch.detected.set()
                return watch

        spool = Spool(tmp_path / "spool")
        pub = ResumedBeforeSchemaPublisher()

        with pytest.raises(SelftestPreconditionError, match="live fleet session"):
            run_selftest(pub, spool, batches=2, interval_s=0.0)

        assert pub.calls == [
            "connect",
            "live_session_probe",
            "watch_open",
            "disconnect_without_publishing",
        ]
        assert pub.schema_calls == []
        assert pub.channel_calls == []
        assert pub.close_calls == 0
        assert list(spool.pending("channels")) == []

    def test_no_beat_ever_arriving_runs_to_completion_normally(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Regression guard: the new ongoing watch must not itself break the
        (still far more common) case where no live session ever appears."""
        from bagel_mcp.sink.publish.selftest import run_selftest

        spool = Spool(tmp_path / "spool")
        pub = FakePublisher()

        result = run_selftest(pub, spool, batches=3, interval_s=0.0)

        assert result["batches"] == 3
        assert pub.close_calls == 1


class TestExclusiveLockDuringRun:
    """P1b (Codex round 3): the whole run holds `spool.exclusive()`, so a
    concurrent writer on the same spool root either waits for it or the run
    refuses cleanly up front -- never an interleaved seq race mid-run."""

    def test_refuses_before_any_side_effect_when_another_writer_holds_the_lock(
        self, tmp_path: pathlib.Path
    ) -> None:
        from bagel_mcp.sink.publish.selftest import SelftestPreconditionError, run_selftest

        root = tmp_path / "spool"
        holder_spool = Spool(root)
        run_spool = Spool(root)
        holding = threading.Event()
        release = threading.Event()

        def hold_the_lock() -> None:
            with holder_spool.exclusive(timeout=1.0):
                holding.set()
                release.wait(timeout=2.0)

        t = threading.Thread(target=hold_the_lock)
        t.start()
        holding.wait(timeout=2.0)

        pub = FakePublisher()
        try:
            with pytest.raises(SelftestPreconditionError, match="another writer holds the spool"):
                run_selftest(pub, run_spool, batches=1, interval_s=0.0, lock_timeout_s=0.1)
        finally:
            release.set()
            t.join()

        # Refused before connecting or touching the spool at all.
        assert pub.calls == []
        assert list(run_spool.pending("channels")) == []

    def test_waits_out_a_briefly_held_lock_then_runs_normally(self, tmp_path: pathlib.Path) -> None:
        from bagel_mcp.sink.publish.selftest import run_selftest

        root = tmp_path / "spool"
        holder_spool = Spool(root)
        run_spool = Spool(root)
        holding = threading.Event()

        def hold_briefly() -> None:
            with holder_spool.exclusive(timeout=1.0):
                holding.set()
                time.sleep(0.15)

        t = threading.Thread(target=hold_briefly)
        t.start()
        holding.wait(timeout=2.0)

        pub = FakePublisher()
        result = run_selftest(pub, run_spool, batches=1, interval_s=0.0, lock_timeout_s=2.0)
        t.join()

        assert result["batches"] == 1
        assert list(run_spool.pending("channels")) == []


class TestSelftestBetweenServiceAppendsDoesNotCauseADuplicate:
    """P1 follow-up (Codex round 3, PR #214): `exclusive()` (P1b) only
    serializes concurrent DISK ACCESS -- it does nothing to refresh a
    DIFFERENT already-open `Spool` instance's in-process seq cache. A
    `FleetService`'s long-lived `Spool` whose cache predates a selftest run
    against the same real spool must get a clean `ValueError` on its next
    append, never a silent duplicate seq."""

    def test_service_next_append_raises_cleanly_instead_of_duplicating(
        self, tmp_path: pathlib.Path
    ) -> None:
        from bagel_mcp.sink.publish.selftest import run_selftest

        root = tmp_path / "spool"

        # The "service": a long-lived Spool instance that has already
        # written and acked one channels record (so nothing is pending when
        # the selftest's precondition check runs against the same root).
        service_spool = Spool(root)
        service_spool.append("channels", 1, {"v": 1, "samples": []})
        service_spool.ack("channels", 1)

        # A selftest run happens on a SEPARATE Spool instance -- simulating
        # a different process (the CLI) against the SAME real spool root.
        selftest_spool = Spool(root)
        pub = FakePublisher()
        run_selftest(pub, selftest_spool, batches=2, interval_s=0.0)

        # The service's cache still says last_seq=1 -- it never saw the
        # selftest's writes. Its next append (seq=2) collides with what the
        # selftest already wrote to disk; this must raise cleanly, not
        # silently duplicate.
        with pytest.raises(ValueError, match="monotonic"):
            service_spool.append("channels", 2, {"v": 1, "samples": []})

        # Disk state is untouched by the rejected call, and the service
        # recovers cleanly via the disk-authoritative next_seq().
        assert list(service_spool.pending("channels")) == []
        correct_seq = service_spool.next_seq("channels")
        assert correct_seq > 2
        service_spool.append("channels", correct_seq, {"v": 1, "samples": []})


class TestMain:
    def test_fleet_disabled_returns_1_no_publisher_constructed(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        import bagel_mcp.sink.publish.selftest as selftest_mod

        monkeypatch.setattr(settings, "FLEET_ENABLED", False)

        def _boom(*args: object, **kwargs: object) -> None:
            raise AssertionError("MqttPublisher must not be constructed")

        monkeypatch.setattr(selftest_mod, "MqttPublisher", _boom)

        rc = selftest_mod.main([])
        assert rc == 1
        err = capsys.readouterr().err
        assert "FLEET_ENABLED" in err

    def test_unenrolled_no_broker_returns_1(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
    ) -> None:
        import bagel_mcp.sink.publish.selftest as selftest_mod

        monkeypatch.setattr(settings, "FLEET_ENABLED", True)
        monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))

        rc = selftest_mod.main([])
        assert rc == 1
        err = capsys.readouterr().err
        assert err.strip() != ""

    def test_dev_broker_returns_0_and_prints_summary(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
    ) -> None:
        import bagel_mcp.sink.publish.selftest as selftest_mod

        # CLI wiring only: the publisher is faked, so the fleet extra need not be installed.
        monkeypatch.setattr(selftest_mod, "require_fleet", lambda: None)

        monkeypatch.setattr(settings, "FLEET_ENABLED", True)
        monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
        monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
        monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

        sentinel = object()
        summary = {"channels": 4, "batches": 3, "samples": 12, "heartbeat": 1, "events": 1}
        captured: dict = {}

        def fake_mqtt_publisher(*args: object, **kwargs: object) -> object:
            captured["publisher_args"] = (args, kwargs)
            return sentinel

        def fake_run_selftest(publisher: object, spool: object, **kwargs: object) -> dict:
            captured["publisher"] = publisher
            captured["spool"] = spool
            captured["kwargs"] = kwargs
            return summary

        monkeypatch.setattr(selftest_mod, "MqttPublisher", fake_mqtt_publisher)
        monkeypatch.setattr(selftest_mod, "run_selftest", fake_run_selftest)

        rc = selftest_mod.main(
            ["--broker", "mqtt://localhost:1883", "--batches", "3", "--interval-s", "0"]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert json.loads(out) == summary
        assert captured["publisher"] is sentinel
        assert captured["kwargs"]["batches"] == 3
        assert captured["kwargs"]["interval_s"] == 0.0

    def test_publisher_gets_the_selftest_client_id_suffix(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Codex round 3 follow-up (PR #214, P2, comment 3925391258):
        without a distinct client id, the selftest's MqttPublisher would
        derive the SAME deterministic client id as the live service's own
        (same tenant/robot) -- the broker kicks the existing session when a
        new connection claims an already-connected client id, so running
        the selftest against an enrolled robot's broker while its real
        streaming service is connected would silently displace it."""
        import bagel_mcp.sink.publish.selftest as selftest_mod

        # CLI wiring only: the publisher is faked, so the fleet extra need not be installed.
        monkeypatch.setattr(selftest_mod, "require_fleet", lambda: None)

        monkeypatch.setattr(settings, "FLEET_ENABLED", True)
        monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
        monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
        monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

        captured: dict = {}

        def fake_mqtt_publisher(*args: object, **kwargs: object) -> object:
            captured["kwargs"] = kwargs
            return object()

        monkeypatch.setattr(selftest_mod, "MqttPublisher", fake_mqtt_publisher)
        monkeypatch.setattr(
            selftest_mod,
            "run_selftest",
            lambda publisher, spool, **kwargs: {
                "channels": 4,
                "batches": 1,
                "samples": 4,
                "heartbeat": 1,
                "events": 1,
            },
        )

        rc = selftest_mod.main(
            ["--broker", "mqtt://localhost:1883", "--batches", "1", "--interval-s", "0"]
        )

        assert rc == 0
        assert captured["kwargs"]["client_id_suffix"] == "/selftest"

    def test_publisher_gets_retain_messages_false(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Codex round 3 follow-up (PR #214, P1, comment 3927023413): the
        selftest keeps publishing AS the robot on the SAME shared topics,
        so its retained publishes would otherwise linger with nothing to
        overwrite them once the run ends -- its fixture schema staying
        retained (a late subscriber decodes live batches against the WRONG
        schema until the live service's next reconnect) and its close()
        beat leaving a retained online:false (the robot looks dead until
        the next live beat)."""
        import bagel_mcp.sink.publish.selftest as selftest_mod

        # CLI wiring only: the publisher is faked, so the fleet extra need not be installed.
        monkeypatch.setattr(selftest_mod, "require_fleet", lambda: None)

        monkeypatch.setattr(settings, "FLEET_ENABLED", True)
        monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
        monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
        monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

        captured: dict = {}

        def fake_mqtt_publisher(*args: object, **kwargs: object) -> object:
            captured["kwargs"] = kwargs
            return object()

        monkeypatch.setattr(selftest_mod, "MqttPublisher", fake_mqtt_publisher)
        monkeypatch.setattr(
            selftest_mod,
            "run_selftest",
            lambda publisher, spool, **kwargs: {
                "channels": 4,
                "batches": 1,
                "samples": 4,
                "heartbeat": 1,
                "events": 1,
            },
        )

        rc = selftest_mod.main(
            ["--broker", "mqtt://localhost:1883", "--batches", "1", "--interval-s", "0"]
        )

        assert rc == 0
        assert captured["kwargs"]["retain_messages"] is False

    def test_load_identity_or_none_is_a_single_load_not_check_then_load(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4 (mirrors control._load_identity_or_none's identical regression
        test): a corrupt/deleted identity must degrade to `None` via a single
        `load_identity()` call caught here, not a separate `is_enrolled()`
        check followed by a `load_identity()` call that could TOCTOU-race it.
        """
        import bagel_mcp.sink.publish.selftest as selftest_mod
        from bagel_mcp.sink.publish import FleetNotEnrolledError

        def _raise(*_a: object, **_kw: object) -> None:
            raise FleetNotEnrolledError("deleted between checks")

        monkeypatch.setattr(selftest_mod, "load_identity", _raise)

        assert selftest_mod._load_identity_or_none(pathlib.Path("/nonexistent")) is None


# -- e2e: gated on a real broker, same idiom as test_mqtt_integration.py. --------


@pytest.mark.skipif(not BROKER, reason="MQTT_TEST_BROKER not set")
def test_selftest_e2e_round_trip(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    import paho.mqtt.client as paho

    import bagel_mcp.sink.publish.selftest as selftest_mod

    inbox: queue.Queue[tuple[str, bytes, bool]] = queue.Queue()
    client = paho.Client(
        callback_api_version=paho.CallbackAPIVersion.VERSION2,
        client_id=f"sub-{uuid.uuid4().hex[:8]}",
        protocol=paho.MQTTv5,
    )
    client.on_message = lambda cl, ud, msg: inbox.put((msg.topic, msg.payload, msg.retain))
    parsed = urlparse(BROKER)
    client.connect(parsed.hostname, parsed.port or 1883)
    client.loop_start()
    client.subscribe("bagel/v1/dev/robot/#", qos=1)
    time.sleep(0.3)

    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    try:
        rc = selftest_mod.main(["--broker", BROKER, "--batches", "3", "--interval-s", "0"])
        assert rc == 0

        got: dict[str, list[tuple[bytes, bool]]] = {}

        def _drain_all(timeout: float = 5.0) -> None:
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    topic, payload, retain = inbox.get(timeout=max(0.0, deadline - time.time()))
                except queue.Empty:
                    return
                got.setdefault(topic, []).append((payload, retain))

        _drain_all()

        schema_topic = "bagel/v1/dev/robot/schema"
        channels_topic = "bagel/v1/dev/robot/channels"
        heartbeat_topic = "bagel/v1/dev/robot/heartbeat"
        events_topic = "bagel/v1/dev/robot/events"

        assert schema_topic in got
        assert channels_topic in got and len(got[channels_topic]) == 3
        seqs = [json.loads(p)["seq"] for p, _ in got[channels_topic]]
        assert seqs == sorted(seqs)
        assert heartbeat_topic in got
        assert events_topic in got and len(got[events_topic]) == 1

        heartbeats = [json.loads(p) for p, _ in got[heartbeat_topic]]
        assert heartbeats[-1] == {
            "v": 1,
            "t": heartbeats[-1]["t"],
            "online": False,
            "reason": "stopped",
        }

        # Codex round 3 follow-up (PR #214, P1, comment 3927023413): every
        # schema/heartbeat publish this run made -- including the final
        # close() beat, captured above -- must be non-retained.
        assert all(retain is False for _, retain in got[schema_topic])
        assert all(retain is False for _, retain in got[heartbeat_topic])
    finally:
        client.loop_stop()
        client.disconnect()


@pytest.mark.skipif(not BROKER, reason="MQTT_TEST_BROKER not set")
def test_selftest_e2e_leaves_no_retained_residue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Codex round 3 follow-up (PR #214, P1, comment 3927023413): after a
    selftest run, a subscriber that only subscribes AFTER the run has
    finished (never watching live) must receive NOTHING retained on the
    schema/heartbeat topics -- `retain_messages=False` must leave no
    residue for a late subscriber to find, not merely avoid delivering
    retained flags to a subscriber that was already watching."""
    import paho.mqtt.client as paho

    import bagel_mcp.sink.publish.selftest as selftest_mod

    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    rc = selftest_mod.main(["--broker", BROKER, "--batches", "1", "--interval-s", "0"])
    assert rc == 0

    inbox: queue.Queue[tuple[str, bytes, bool]] = queue.Queue()
    client = paho.Client(
        callback_api_version=paho.CallbackAPIVersion.VERSION2,
        client_id=f"fresh-sub-{uuid.uuid4().hex[:8]}",
        protocol=paho.MQTTv5,
    )
    client.on_message = lambda cl, ud, msg: inbox.put((msg.topic, msg.payload, msg.retain))
    parsed = urlparse(BROKER)
    client.connect(parsed.hostname, parsed.port or 1883)
    client.loop_start()
    # Subscribed only now, well after main() (and its close()) returned --
    # any retained message on these topics would be replayed immediately.
    client.subscribe("bagel/v1/dev/robot/#", qos=1)
    time.sleep(0.5)

    try:
        retained_topics: list[str] = []
        deadline = time.time() + 1.0
        while time.time() < deadline:
            try:
                topic, _payload, retain = inbox.get(timeout=max(0.0, deadline - time.time()))
            except queue.Empty:
                break
            if retain:
                retained_topics.append(topic)
        assert retained_topics == []
    finally:
        client.loop_stop()
        client.disconnect()


@pytest.mark.skipif(not BROKER, reason="MQTT_TEST_BROKER not set")
def test_selftest_e2e_refuses_while_a_live_session_is_connected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """Codex round 3 follow-up (PR #214, P1, comment 3927287968): a fake
    "live" retained heartbeat (`online: true`) on the robot's own
    heartbeat topic -- exactly what a real, connected `FleetService` would
    leave retained -- must make the selftest refuse cleanly before
    publishing anything. Once that retained message is cleared (a
    paused/stopped service, or nothing at all), the identical selftest
    command succeeds."""
    import paho.mqtt.client as paho

    import bagel_mcp.sink.publish.selftest as selftest_mod

    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    heartbeat_topic = "bagel/v1/dev/robot/heartbeat"
    parsed = urlparse(BROKER)
    fake_live = paho.Client(
        callback_api_version=paho.CallbackAPIVersion.VERSION2,
        client_id=f"fake-live-{uuid.uuid4().hex[:8]}",
        protocol=paho.MQTTv5,
    )
    fake_live.connect(parsed.hostname, parsed.port or 1883)
    fake_live.loop_start()

    try:
        # Simulate a live, connected service's own retained heartbeat.
        info = fake_live.publish(
            heartbeat_topic, json.dumps({"v": 1, "online": True}), qos=1, retain=True
        )
        info.wait_for_publish(timeout=5.0)
        time.sleep(0.3)  # give the broker a moment to actually retain it

        rc = selftest_mod.main(["--broker", BROKER, "--batches", "1", "--interval-s", "0"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "live fleet session" in err

        # Clear the fake live beat -- an empty retained payload deletes it,
        # same as a real broker's retained state once nothing claims it.
        info = fake_live.publish(heartbeat_topic, "", qos=1, retain=True)
        info.wait_for_publish(timeout=5.0)
        time.sleep(0.3)

        rc2 = selftest_mod.main(["--broker", BROKER, "--batches", "1", "--interval-s", "0"])
        capsys.readouterr()
        assert rc2 == 0
    finally:
        fake_live.loop_stop()
        fake_live.disconnect()


# -- round-11 (Codex review, comment 3928569268): the mid-run watch must
# trigger on any live session activity, not just an `online: true` beat, and
# must not depend on the heartbeat topic alone (a resuming service's
# heartbeat thread can be stuck behind this selftest's own spool lock while
# its router still reconnects and republishes the schema regardless). ------


@pytest.mark.skipif(not BROKER, reason="MQTT_TEST_BROKER not set")
def test_selftest_e2e_pre_existing_retained_schema_does_not_false_abort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
) -> None:
    """Codex round 3 follow-up (PR #214, P1, comment 3928569268), proof (a):
    a retained schema ALWAYS exists on a robot's schema topic once
    anything has ever run there for real (the live service's own pre-pause
    schema, if nothing else). `watch_live_session()`'s `retainHandling=2`
    subscribe option must suppress that replay -- otherwise a content-
    agnostic "ANY delivery = abort" watch would false-abort every single
    run, instantly, even with no other session anywhere near the robot."""
    import paho.mqtt.client as paho

    import bagel_mcp.sink.publish.selftest as selftest_mod

    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    schema_topic = "bagel/v1/dev/robot/schema"
    parsed = urlparse(BROKER)
    injector = paho.Client(
        callback_api_version=paho.CallbackAPIVersion.VERSION2,
        client_id=f"pre-existing-schema-{uuid.uuid4().hex[:8]}",
        protocol=paho.MQTTv5,
    )
    injector.connect(parsed.hostname, parsed.port or 1883)
    injector.loop_start()

    try:
        # Simulate a real robot's own pre-pause retained schema, already
        # sitting on the broker before this selftest run ever subscribes.
        info = injector.publish(
            schema_topic, json.dumps({"v": 1, "channels": [{"c": "imu.x"}]}), qos=1, retain=True
        )
        info.wait_for_publish(timeout=5.0)
        time.sleep(0.3)  # give the broker a moment to actually retain it

        rc = selftest_mod.main(["--broker", BROKER, "--batches", "2", "--interval-s", "0.1"])
        err = capsys.readouterr().err
        assert rc == 0, err
    finally:
        # Clear the retained schema -- don't leave residue for later tests.
        info = injector.publish(schema_topic, "", qos=1, retain=True)
        info.wait_for_publish(timeout=5.0)
        time.sleep(0.2)
        injector.loop_stop()
        injector.disconnect()


@pytest.mark.skipif(not BROKER, reason="MQTT_TEST_BROKER not set")
def test_selftest_e2e_new_schema_publish_mid_run_aborts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
) -> None:
    """Codex round 3 follow-up (PR #214, P1, comment 3928569268), proof (b)
    -- the core fix itself, end to end: a resuming service's heartbeat
    thread can be stuck behind this selftest run's own spool lock and
    never emit a beat, while its router still reconnects and republishes
    the schema regardless. A NEW (non-retained) schema publish from a
    DIFFERENT client, injected partway through a real multi-batch run,
    must abort it before the run completes -- proving the watch doesn't
    depend on the heartbeat topic, or on any lock, at all."""
    import paho.mqtt.client as paho

    import bagel_mcp.sink.publish.selftest as selftest_mod

    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    schema_topic = "bagel/v1/dev/robot/schema"
    parsed = urlparse(BROKER)
    injector = paho.Client(
        callback_api_version=paho.CallbackAPIVersion.VERSION2,
        client_id=f"mid-run-schema-{uuid.uuid4().hex[:8]}",
        protocol=paho.MQTTv5,
    )
    injector.connect(parsed.hostname, parsed.port or 1883)
    injector.loop_start()

    # The START-of-run probe (`_check_no_live_session`) has NO retained
    # heartbeat to find here, so it blocks for the full
    # `DEFAULT_LIVE_SESSION_PROBE_TIMEOUT_S` before the ongoing watch even
    # opens -- the injection must land safely AFTER that fixed delay, not
    # merely "partway through main()", or it fires before anything is
    # subscribed and is simply never seen.
    probe_wait_s = selftest_mod.DEFAULT_LIVE_SESSION_PROBE_TIMEOUT_S

    def _inject_mid_run() -> None:
        time.sleep(probe_wait_s + 0.2)  # land after the watch opens, mid-batch-phase
        info = injector.publish(
            schema_topic, json.dumps({"v": 1, "channels": [{"c": "imu.x"}]}), qos=1, retain=False
        )
        info.wait_for_publish(timeout=5.0)

    injector_thread = threading.Thread(target=_inject_mid_run)
    injector_thread.start()
    try:
        rc = selftest_mod.main(["--broker", BROKER, "--batches", "10", "--interval-s", "0.2"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "live fleet session" in err
    finally:
        injector_thread.join()
        injector.loop_stop()
        injector.disconnect()


@pytest.mark.skipif(not BROKER, reason="MQTT_TEST_BROKER not set")
def test_selftest_e2e_online_true_beat_mid_run_aborts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
) -> None:
    """Codex round 3 follow-up (PR #214, P1, comment 3928569268), proof (c):
    the pre-existing heartbeat-topic trigger, proven again specifically
    MID-run -- `test_selftest_e2e_refuses_while_a_live_session_is_connected`
    only proves the START-of-run case. A resumed service's own live
    `online: true` heartbeat, injected partway through a real multi-batch
    run, must still abort it."""
    import paho.mqtt.client as paho

    import bagel_mcp.sink.publish.selftest as selftest_mod

    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    heartbeat_topic = "bagel/v1/dev/robot/heartbeat"
    parsed = urlparse(BROKER)
    injector = paho.Client(
        callback_api_version=paho.CallbackAPIVersion.VERSION2,
        client_id=f"mid-run-heartbeat-{uuid.uuid4().hex[:8]}",
        protocol=paho.MQTTv5,
    )
    injector.connect(parsed.hostname, parsed.port or 1883)
    injector.loop_start()

    # Same timing note as the schema-topic sibling test above: the
    # START-of-run probe blocks for the full
    # `DEFAULT_LIVE_SESSION_PROBE_TIMEOUT_S` before the ongoing watch opens.
    probe_wait_s = selftest_mod.DEFAULT_LIVE_SESSION_PROBE_TIMEOUT_S

    def _inject_mid_run() -> None:
        time.sleep(probe_wait_s + 0.2)
        info = injector.publish(
            heartbeat_topic, json.dumps({"v": 1, "online": True}), qos=1, retain=True
        )
        info.wait_for_publish(timeout=5.0)

    injector_thread = threading.Thread(target=_inject_mid_run)
    injector_thread.start()
    try:
        rc = selftest_mod.main(["--broker", BROKER, "--batches", "10", "--interval-s", "0.2"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "live fleet session" in err
    finally:
        injector_thread.join()
        # Clear the retained heartbeat -- don't leave residue for later tests.
        info = injector.publish(heartbeat_topic, "", qos=1, retain=True)
        info.wait_for_publish(timeout=5.0)
        time.sleep(0.2)
        injector.loop_stop()
        injector.disconnect()


@pytest.mark.skipif(not BROKER, reason="MQTT_TEST_BROKER not set")
def test_selftest_e2e_clean_run_is_stable_across_repeats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture
) -> None:
    """Codex round 3 follow-up (PR #214, P1, comment 3928569268), proof
    (d): the new two-topic, `noLocal` + `retainHandling=2` watch must not
    itself introduce flakiness into the ordinary clean-run case -- run it
    three times back to back and require every run to succeed."""
    import bagel_mcp.sink.publish.selftest as selftest_mod

    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_DEV_INSECURE", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    for attempt in range(3):
        rc = selftest_mod.main(["--broker", BROKER, "--batches", "2", "--interval-s", "0"])
        err = capsys.readouterr().err
        assert rc == 0, f"attempt {attempt}: {err}"
