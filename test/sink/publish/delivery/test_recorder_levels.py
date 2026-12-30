"""C2: operator-owned recorder levels driven by fleet.desired.v1 recorder.* keys."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.delivery import desired, recorder_levels, worker
from bagel_mcp.sink.publish.delivery.desired import DesiredState
from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime, RuntimeFailureError
from test.sink.publish.delivery.test_desired import MINE, Channel, Clock, cloud_accepts, fetched

SOURCE = {"sink": "mqtt", "host": "broker", "port": 1883, "topics": ["temp", "pressure", "imu"]}
LEVELS = {
    "normal": {"topics": [], "min_interval_seconds": 60},
    "detailed": {"topics": ["pressure", "imu"], "min_interval_seconds": 5},
}
SPEC = {"topics": ["temp"], "trigger": {"topic": "temp"}}


def config(levels: dict | None = LEVELS) -> dict:
    value = {"sources": {"sensors": SOURCE}}
    if levels is not None:
        value["recorder"] = {"levels": levels}
    return value


# Operator configuration ------------------------------------------------------


def test_levels_come_only_from_operator_config() -> None:
    assert recorder_levels.levels(config(), SOURCE) == LEVELS
    assert recorder_levels.levels(config(None), SOURCE) is None


@pytest.mark.parametrize(
    "levels",
    [
        {"normal": LEVELS["normal"]},  # detailed missing
        {**LEVELS, "turbo": LEVELS["normal"]},  # unknown level name
        {**LEVELS, "detailed": {"topics": ["not_approved"], "min_interval_seconds": 5}},
        {**LEVELS, "detailed": {"topics": ["sensors/#"], "min_interval_seconds": 5}},
        {**LEVELS, "detailed": {"topics": [], "min_interval_seconds": -1}},
        {**LEVELS, "detailed": {"topics": [], "min_interval_seconds": 5, "path": "/x"}},
    ],
)
def test_bad_operator_levels_are_refused(levels: dict) -> None:
    with pytest.raises(ValueError):
        recorder_levels.levels(config(levels), SOURCE)


def test_each_level_records_the_capture_topics_plus_its_own() -> None:
    assert worker.level_topics(SPEC, LEVELS) == {
        "normal": ["temp"],
        "detailed": ["temp", "pressure", "imu"],
    }
    assert worker.level_topics(SPEC, None) == {"normal": ["temp"]}


# Worker-side switching ---------------------------------------------------------


def test_level_switch_is_a_command_not_a_restart() -> None:
    state = recorder_levels.Recorder(LEVELS)
    reply = worker.command("level detailed\n", state, "d1")
    assert reply == {"type": "recorder", "digest": "d1", "level": "detailed", "max_bytes": None}
    assert worker.admit(state, "d1") == ("detailed", None)


@pytest.mark.parametrize(
    "line", ["level turbo", "level /camera/image_raw", "topics /cmd_vel", "max_bytes lots"]
)
def test_unknown_level_and_other_commands_are_refused(line: str) -> None:
    state = recorder_levels.Recorder(LEVELS)
    assert worker.command(line, state, "d1")["type"] == "failed"
    assert state.level == "normal"


def test_commands_without_operator_levels_are_refused() -> None:
    assert worker.command("level detailed", None, "d1")["type"] == "failed"


def test_rate_comes_from_the_current_level() -> None:
    clock = Clock()
    state = recorder_levels.Recorder(LEVELS, clock=clock)
    state.record(10)
    clock.now = 10
    assert state.admit() == "rate"  # normal: at most once per 60 s
    state.set_level("detailed")
    assert state.admit() is None  # detailed: once per 5 s


def test_max_bytes_stops_the_detailed_window_and_reports_once() -> None:
    clock = Clock()
    state = recorder_levels.Recorder(LEVELS, clock=clock)
    state.set_level("detailed")
    state.set_max_bytes(100)
    for _ in range(2):
        clock.now += 5
        assert worker.admit(state, "d1") == ("detailed", None)
        state.record(60)
    clock.now += 5
    level, event = worker.admit(state, "d1")
    assert event == {
        "type": "truncated",
        "digest": "d1",
        "level": "detailed",
        "window_bytes": 120,
        "max_bytes": 100,
    }
    clock.now += 5
    assert worker.admit(state, "d1")[1] == {"type": "skipped", "reason": "max_bytes"}
    state.set_level("normal")
    state.set_level("detailed")  # a new window starts empty
    clock.now += 5
    assert worker.admit(state, "d1") == ("detailed", None)


def test_normal_level_is_not_capped_by_max_bytes() -> None:
    state = recorder_levels.Recorder(LEVELS)
    state.set_max_bytes(1)
    state.record(10)
    state.last = None
    assert state.admit() is None


# Supervisor side ---------------------------------------------------------------


class Process:
    def poll(self) -> None:
        return None


class FakeWorker:
    def __init__(self) -> None:
        self.job = {"digest": "d1"}
        self.process = Process()
        self.commands: list[str] = []
        self.truncations: list[dict] = []
        self.stopped = False
        self.fail_commands = self.refuse = self.recorder_failed = False
        self.activated_with: tuple[str, ...] = ()
        self.fail_prefixes: tuple[str, ...] = ()
        self.failure = "Bagel did not acknowledge recorder"
        self.failure_type = RuntimeFailureError
        self.fail_counts: dict[str, int] = {}  # exact command -> times it still fails

    def drain_truncations(self) -> list[dict]:
        events, self.truncations = self.truncations, []
        return events

    def command(self, line: str) -> None:
        self.commands_sent = getattr(self, "commands_sent", 0) + 1  # as Worker.command
        if self.fail_counts.get(line, 0) > 0:
            self.fail_counts[line] -= 1
            raise self.failure_type(self.failure)
        if self.fail_commands or any(line.startswith(p) for p in self.fail_prefixes):
            raise self.failure_type(self.failure)
        self.commands.append(line)

    def activate(self, recorder: tuple[str, ...] = ()) -> None:
        self.activated_with = recorder
        self.recorder_failed = self.refuse and bool(recorder)

    def stop(self) -> None:
        self.stopped = True


def runtime(tmp_path: Path, levels: dict | None = LEVELS) -> tuple[BagelRuntime, FakeWorker]:
    sources = tmp_path / "sources.json"
    sources.write_text(json.dumps(config(levels)))
    value = BagelRuntime(tmp_path / "releases", sources)
    value.worker = FakeWorker()
    return value, value.worker


def test_runtime_switches_the_running_capture_without_restart(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    value.prepare = lambda job: pytest.fail("a level switch must not prepare a worker")
    value.set_level("detailed")
    value.set_max_bytes(1024)
    value.set_level(None)  # the key left the document: back to normal
    assert running.commands == ["level detailed", "max_bytes 1024", "level normal"]
    assert value.worker is running and not running.stopped


def test_new_capture_gets_the_desired_settings_before_it_subscribes(tmp_path: Path) -> None:
    value, _ = runtime(tmp_path)
    value.set_level("detailed")
    value.set_max_bytes(2048)
    replacement = FakeWorker()
    value._activate_worker(replacement)
    # Installed by activate() before subscriptions start, cap before level.
    assert replacement.activated_with == ("max_bytes 2048", "level detailed")
    assert value.worker is replacement and not value.take_recorder_stale()


def test_refused_settings_on_a_new_capture_are_flagged_for_reapply(tmp_path: Path) -> None:
    value, _ = runtime(tmp_path)
    value.set_level("detailed")
    replacement = FakeWorker()
    replacement.refuse = True
    value._activate_worker(replacement)
    assert value.worker is replacement  # the capture still runs, at normal
    assert value.recorder == {"level": None, "max_bytes": None}
    assert value.take_recorder_stale() and not value.take_recorder_stale()


def test_settings_are_cached_only_after_the_capture_accepts_them(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    running.fail_commands = True
    with pytest.raises(RuntimeFailureError):
        value.set_level("detailed")
    with pytest.raises(RuntimeFailureError):
        value.set_max_bytes(100)
    assert value.recorder == {"level": None, "max_bytes": None}
    assert value._initial_recorder() == ()  # a replacement would not inherit them


def test_worker_applies_settings_before_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    events = []
    monkeypatch.setattr(worker, "emit", events.append)
    monkeypatch.setattr("sys.stdin", io.StringIO("max_bytes 10\nlevel detailed\nactivate\n"))
    state = recorder_levels.Recorder(LEVELS)
    assert worker.await_activation(state, "d1") is True
    assert (state.level, state.max_bytes) == ("detailed", 10)
    assert [e["type"] for e in events] == ["recorder", "recorder"]
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert worker.await_activation(state, "d1") is False


def test_sink_budget_covers_the_union_of_level_topics() -> None:
    assert worker.sink_budget(100, 3) == 800
    assert worker.sink_budget(100, 9) == 900


def test_runtime_refuses_unknown_level(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    with pytest.raises(ValueError):
        value.set_level("turbo")
    assert running.commands == []


def test_runtime_without_operator_levels_is_unsupported(tmp_path: Path) -> None:
    value, _ = runtime(tmp_path, levels=None)
    with pytest.raises(recorder_levels.RecorderUnsupportedError):
        value.set_level("detailed")


def test_unreadable_operator_config_fails_the_key(tmp_path: Path) -> None:
    value, _ = runtime(tmp_path)
    Path(value.sources).write_text("{")
    with pytest.raises(RuntimeFailureError):
        value.set_level("detailed")


# End to end through the desired-state client -------------------------------------


def client(tmp_path: Path, value: BagelRuntime, channel: Channel) -> DesiredState:
    return DesiredState(
        tmp_path / "state",
        channel,
        lambda: dict(MINE),
        appliers=desired.appliers_for(value),
        clock=Clock(),
    )


def test_recorder_keys_are_applied_once_configured(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 4096}))
    client(tmp_path, value, channel).tick()
    keys = channel.reports[0]["keys"]
    assert keys == {
        "recorder.level": {"status": "applied"},
        "recorder.max_bytes": {"status": "applied"},
    }
    assert running.commands == ["max_bytes 4096", "level detailed"]  # the cap first


def test_recorder_keys_unsupported_without_operator_levels(tmp_path: Path) -> None:
    value, running = runtime(tmp_path, levels=None)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed"}))
    client(tmp_path, value, channel).tick()
    assert channel.reports[0]["keys"]["recorder.level"]["status"] == "unsupported"
    assert running.commands == []


def test_cloud_topic_content_never_reaches_the_capture(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    effective = {
        "recorder.level": "/camera/image_raw",
        "recorder.topics": ["/camera/image_raw"],
        "recorder.detailed.topics": ["/cmd_vel"],
    }
    channel = Channel(fetched(effective))
    client(tmp_path, value, channel).tick()
    keys = channel.reports[0]["keys"]
    assert keys["recorder.level"]["status"] == "failed"
    assert keys["recorder.topics"]["status"] == "unsupported"
    assert keys["recorder.detailed.topics"]["status"] == "unsupported"
    assert running.commands == []  # nothing was sent to the capture


def test_truncation_becomes_a_gap_the_cloud_accepts(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.truncations.append(
        {"type": "truncated", "level": "detailed", "window_bytes": 120, "max_bytes": 100}
    )
    desired.record_truncations(state, value.take_truncations())
    state.tick()
    [gap] = channel.reports[-1]["gaps"]
    assert gap["key"] == "recorder.max_bytes" and gap["kind"] == "truncated_at_max_bytes"
    assert cloud_accepts(channel.reports[-1])
    assert value.take_truncations() == []


def test_a_failed_key_is_still_reverted_when_it_leaves_the_document(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_commands = True  # the capture refuses the switch
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    assert channel.reports[-1]["keys"]["recorder.level"]["status"] == "failed"
    running.fail_commands = False
    channel.response = fetched({})
    state.tick()
    assert running.commands == ["level normal"]  # reverted, not left half-applied


def test_reapply_after_a_refused_new_capture(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    replacement = FakeWorker()
    replacement.refuse = True
    value._activate_worker(replacement)
    assert value.take_recorder_stale()
    state.reapply()
    assert replacement.commands == ["level detailed"]
    assert value.recorder["level"] == "detailed"


def test_withdrawal_returns_to_normal_before_lifting_the_cap(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    channel.response = fetched({})
    state.tick()
    assert running.commands[-2:] == ["level normal", "max_bytes 0"]


def test_a_failed_revert_is_reported_and_retried(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.fail_commands = True  # the capture cannot take the withdrawal yet
    channel.response = fetched({})
    state.tick()
    report = channel.reports[-1]
    assert report["keys"]["recorder.level"]["status"] == "failed"
    assert [g["kind"] for g in report["gaps"]] == ["apply_failed"]
    assert value.recorder["level"] == "detailed"  # still what runs, and reported so
    state.tick()  # still failing: no second gap
    assert sum(len(r["gaps"]) for r in channel.reports) == 1
    running.fail_commands = False
    state.tick()  # the same document; the pending revert is retried
    assert value.recorder["level"] is None  # reset: back to normal
    assert channel.reports[-1]["keys"] == {}
    assert state.state["pending_resets"] == []


def test_worker_echoes_the_command_id() -> None:
    state = recorder_levels.Recorder(LEVELS)
    assert worker.command("#7 level detailed", state, "d1")["id"] == "7"
    assert worker.command("#8 level turbo", state, "d1") == {
        "type": "failed",
        "error": "ValueError",
        "id": "8",
    }
    assert "id" not in worker.command("level normal", state, "d1")


def _live_worker() -> object:
    import io
    import queue

    from bagel_mcp.sink.publish.delivery.runtime import Worker

    class Proc:
        stdin = io.StringIO()

        def poll(self) -> None:
            return None

    value = object.__new__(Worker)
    value.job, value.events, value.process = {"digest": "d1"}, queue.Queue(), Proc()
    return value


def test_a_late_reply_never_acknowledges_a_later_command() -> None:
    running = _live_worker()
    running.commands_sent = 1  # command #1 timed out earlier
    running.events.put({"type": "recorder", "digest": "d1", "id": "1", "level": "detailed"})
    running.events.put({"type": "failed", "error": "ValueError", "id": "1"})
    with pytest.raises(RuntimeFailureError, match="did not acknowledge"):
        running.wait("recorder", timeout=0.5, command_id="2")  # stale replies only
    running.events.put({"type": "recorder", "digest": "d1", "id": "1"})
    running.events.put({"type": "recorder", "digest": "d1", "id": "2", "max_bytes": 5})
    running.wait("recorder", timeout=2, command_id="2")  # the matching reply counts


def test_commands_carry_increasing_ids() -> None:
    running = _live_worker()
    running.events.put({"type": "recorder", "digest": "d1", "id": "1"})
    running.events.put({"type": "recorder", "digest": "d1", "id": "2"})
    running.command("max_bytes 5")
    running.command("level detailed")
    assert running.process.stdin.getvalue() == "#1 max_bytes 5\n#2 level detailed\n"


def test_failed_reset_after_an_invalid_value_is_retried(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    assert value.recorder["level"] == "detailed"
    running.fail_commands = True  # the capture cannot take the reset yet
    channel.response = fetched({"recorder.level": "/camera/image_raw"})  # invalid value
    state.tick()
    status = channel.reports[-1]["keys"]["recorder.level"]
    assert status["status"] == "failed" and "not reverted" in status["detail"]
    assert value.recorder["level"] == "detailed" and state.state["pending_resets"]
    running.fail_commands = False
    state.tick()  # unchanged document: the pending reset is retried
    assert value.recorder["level"] is None  # reset: back to normal
    assert state.state["pending_resets"] == []
    status = channel.reports[-1]["keys"]["recorder.level"]
    assert status["status"] == "failed" and "not reverted" not in status["detail"]


def test_a_pending_reset_survives_another_document_change(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.fail_commands = True
    channel.response = fetched({"recorder.level": "/camera/image_raw"})
    state.tick()
    channel.response = fetched({"recorder.level": "/camera/depth", "labels": ["site-b"]})
    state.tick()  # a new, still invalid document while the reset is pending
    assert state.state["pending_resets"] == ["recorder.level"]
    assert state.state["pending_resets"].count("recorder.level") == 1
    running.fail_commands = False
    state.tick()
    assert (
        value.recorder["level"] is None
    )  # reset: back to normal and state.state["pending_resets"] == []


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        # Back to normal while the cap is withdrawn: the level changes first.
        (
            {"recorder.level": "detailed", "recorder.max_bytes": 100},
            {"recorder.level": "normal"},
            ["level normal", "max_bytes 0"],
        ),
        # Back to normal with a new cap: still the level first.
        (
            {"recorder.level": "detailed", "recorder.max_bytes": 100},
            {"recorder.level": "normal", "recorder.max_bytes": 500},
            ["level normal", "max_bytes 500"],
        ),
        # Into detailed with a new cap: the cap first.
        (
            {"recorder.level": "normal", "recorder.max_bytes": 100},
            {"recorder.level": "detailed", "recorder.max_bytes": 50},
            ["max_bytes 50", "level detailed"],
        ),
    ],
)
def test_detailed_never_runs_without_its_cap_on_mixed_changes(
    tmp_path: Path, before: dict, after: dict, expected: list
) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched(before))
    state = client(tmp_path, value, channel)
    state.tick()
    running.commands.clear()
    channel.response = fetched(after)
    state.tick()
    assert running.commands == expected


def test_a_timed_out_attempt_is_reverted_when_its_replacement_is_invalid(
    tmp_path: Path,
) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_commands = True  # 'level detailed' times out (it may still have run)
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    assert channel.reports[-1]["keys"]["recorder.level"]["status"] == "failed"
    running.fail_commands = False
    channel.response = fetched({"recorder.level": "/camera/image_raw"})  # invalid
    state.tick()
    assert running.commands == ["level normal"]  # the attempt is reverted, not ignored
    assert state.state["pending_resets"] == []


def test_resets_go_through_after_the_operator_removes_levels(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    Path(value.sources).write_text(json.dumps(config(None)))  # recorder section removed
    channel.response = fetched({})
    state.tick()
    assert running.commands[-2:] == ["level normal", "max_bytes 0"]  # the capture is reset
    assert value.recorder == {"level": None, "max_bytes": None}
    assert state.state["pending_resets"] == []


def test_a_reset_reaches_a_capture_that_took_a_timed_out_command(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    running.commands_sent = 1  # an earlier command timed out; it may have taken effect
    value.set_level(None)
    assert running.commands == ["level normal"]


def test_no_reset_is_sent_to_an_untouched_capture(tmp_path: Path) -> None:
    value, running = runtime(tmp_path, levels=None)
    value.set_level(None)  # nothing to undo, and no operator levels: a no-op
    value.set_max_bytes(None)
    assert running.commands == []


def test_truncations_survive_stopping_or_replacing_the_capture(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    running.truncations.append({"type": "truncated", "window_bytes": 120, "max_bytes": 100})
    value.stop()  # the control loop stops the capture before the desired tick drains
    replacement = FakeWorker()
    replacement.truncations.append({"type": "truncated", "window_bytes": 9, "max_bytes": 5})
    value._activate_worker(replacement)
    assert [e["window_bytes"] for e in value.take_truncations()] == [120, 9]
    assert value.take_truncations() == []


def test_truncation_from_a_stopped_capture_reaches_the_report(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.truncations.append({"type": "truncated", "window_bytes": 120, "max_bytes": 100})
    value.stop()
    desired.record_truncations(state, value.take_truncations())
    state.tick()
    [gap] = channel.reports[-1]["gaps"]
    assert gap["kind"] == "truncated_at_max_bytes" and cloud_accepts(channel.reports[-1])


def test_bytes_of_a_failed_detailed_capture_count_toward_the_cap(tmp_path: Path) -> None:
    artifacts = tmp_path / "releases" / "r1" / "artifacts"
    artifacts.mkdir(parents=True)
    state = recorder_levels.Recorder(LEVELS)
    state.set_level("detailed")
    state.set_max_bytes(100)

    def failing_capture(used: int | None) -> dict:
        (artifacts / "capture.csv").write_bytes(b"x" * 150)  # written, then a later step fails
        return {"type": "execution", "status": "failed", "error": "OSError"}

    event = worker.accounted(state, "detailed", artifacts.parent, failing_capture)
    assert event["status"] == "failed" and event["level"] == "detailed"
    assert state.window_bytes == 150
    assert worker.admit(state, "d1")[1]["type"] == "truncated"  # the cap now stops captures


def test_accounting_is_a_passthrough_without_operator_levels(tmp_path: Path) -> None:
    event = {"type": "execution", "status": "completed"}
    assert worker.accounted(None, "normal", tmp_path, lambda used: event) is event
    assert "level" not in event


def test_no_truncation_is_lost_between_the_reader_and_a_drain() -> None:
    """Force a drain into the middle of an append: it must wait, not lose the event."""
    import threading

    from bagel_mcp.sink.publish.delivery.runtime import Worker

    appending, release = threading.Event(), threading.Event()

    class SlowList(list):
        def append(self, item: object) -> None:
            appending.set()  # the reader is inside its append
            release.wait(5)
            super().append(item)

    running = object.__new__(Worker)
    running.truncations, running._truncations_lock = SlowList(), threading.Lock()
    reader = threading.Thread(target=running.record_truncation, args=({"n": 1},))
    reader.start()
    assert appending.wait(5)
    drained: list[dict] = []
    returned = threading.Event()

    def drain() -> None:
        drained.extend(list(running.drain_truncations()))
        returned.set()

    drainer = threading.Thread(target=drain)
    drainer.start()
    # Without the lock the drain returns at once, missing the event; with it,
    # the drain blocks until the append ends, and this wait times out.
    returned.wait(2)
    release.set()
    reader.join(5)
    drainer.join(5)
    assert drained + running.drain_truncations() == [{"n": 1}]


def test_explicit_normal_returns_a_capture_after_levels_are_removed(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    Path(value.sources).write_text(json.dumps(config(None)))  # recorder section removed
    channel.response = fetched({"recorder.level": "normal"})  # explicit normal, cap withdrawn
    state.tick()
    assert running.commands[-2:] == ["level normal", "max_bytes 0"]  # normal first, then uncap
    assert value.recorder == {"level": None, "max_bytes": None}
    assert channel.reports[-1]["keys"]["recorder.level"] == {"status": "applied"}


def test_explicit_normal_without_levels_or_anything_to_undo_is_unsupported(
    tmp_path: Path,
) -> None:
    value, running = runtime(tmp_path, levels=None)
    with pytest.raises(recorder_levels.RecorderUnsupportedError):
        value.set_level("normal")
    assert running.commands == []


# Round 1 review on fd1750c ---------------------------------------------------------


def test_an_invalid_cap_holds_detailed_at_normal(tmp_path: Path) -> None:
    """P2-A: detailed with a 100 MB cap, then a document asking for a 3 GiB cap."""
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100 << 20}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.commands.clear()
    channel.response = fetched({"recorder.level": "detailed", "recorder.max_bytes": 3221225472})
    state.tick()
    # Back to normal before the old cap is lifted: never detailed and uncapped.
    assert running.commands == ["level normal", "max_bytes 0"]
    keys = channel.reports[-1]["keys"]
    assert keys["recorder.max_bytes"]["status"] == "failed"
    assert keys["recorder.level"]["status"] == "failed"
    assert keys["recorder.level"]["detail"].startswith(desired.HELD_AT_NORMAL)
    assert "2 GiB" in keys["recorder.level"]["detail"]  # the cap's reason is carried over
    assert value.recorder == {"level": None, "max_bytes": None}


def test_a_cap_that_cannot_be_installed_holds_detailed_at_normal(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_prefixes = ("max_bytes ",)  # the cap command times out
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    client(tmp_path, value, channel).tick()
    assert "level detailed" not in running.commands
    assert channel.reports[-1]["keys"]["recorder.level"]["status"] == "failed"
    assert value.recorder["level"] is None


def test_a_new_capture_is_not_made_detailed_when_its_cap_fails() -> None:
    from bagel_mcp.sink.publish.delivery.runtime import Worker

    sent = []
    replacement = object.__new__(Worker)
    replacement.recorder_failed = False

    def command(line: str) -> None:
        sent.append(line)
        if line.startswith("max_bytes "):
            raise RuntimeFailureError("Bagel did not acknowledge recorder")

    replacement.command = command
    replacement.process = type("P", (), {"stdin": __import__("io").StringIO()})()
    replacement.wait = lambda kind, **_: None
    replacement.activate(("max_bytes 100", "level detailed"))
    assert sent == ["max_bytes 100"] and replacement.recorder_failed


def test_explicit_normal_with_no_capture_and_levels_removed_clears_the_cache(
    tmp_path: Path,
) -> None:
    """P2-B, the fleet reviewer's probe: stop, remove levels, normal, restore, activate."""
    value, _ = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    value.stop()  # no capture running
    Path(value.sources).write_text(json.dumps(config(None)))
    channel.response = fetched({"recorder.level": "normal"})
    state.tick()
    assert channel.reports[-1]["keys"]["recorder.level"]["status"] == "unsupported"
    assert value.recorder["level"] is None
    Path(value.sources).write_text(json.dumps(config()))  # levels restored
    replacement = FakeWorker()
    value._activate_worker(replacement)
    assert "level detailed" not in replacement.activated_with


@pytest.mark.parametrize(
    ("levels", "settings", "reason"),
    [
        (  # a level topic not approved for this source
            {**LEVELS, "detailed": {"topics": ["not_here"], "min_interval_seconds": 5}},
            {},
            "recorder_levels_invalid_for_source",
        ),
        (  # more topics than one capture may hold
            {
                **LEVELS,
                "detailed": {"topics": [f"t{i}" for i in range(8)], "min_interval_seconds": 5},
            },
            {},
            "recorder_levels_exceed_topic_limit",
        ),
        (  # the extra topics break the storage limits
            LEVELS,
            {"buffer_bytes_per_topic": 1 << 20, "artifact_quota_bytes": 5 << 20},
            "recorder_levels_exceed_storage_limits",
        ),
    ],
)
def test_a_recorder_section_that_does_not_fit_degrades_to_normal(
    levels: dict, settings: dict, reason: str
) -> None:
    """P2-C: the baseline capture still prepares, with the levels dropped."""
    from bagel_mcp.sink.publish.delivery import contract

    source = {**SOURCE, "topics": [*SOURCE["topics"], *(f"t{i}" for i in range(8))]}
    spec = {
        "schema": contract.SCHEMA,
        "name": "c",
        "source": "sensors",
        "topics": ["temp"],
        "trigger": {"kind": "periodic", "topic": "temp", "every_seconds": 5},
        "lookback_seconds": 5,
        "output_format": "csv",
    }
    cfg = {**config(levels), **settings}
    assert worker.plan_levels(spec, cfg, source) == (None, reason)
    assert worker.level_topics(spec, None) == {"normal": ["temp"]}  # the baseline capture
    worker.storage_limits(cfg, len(spec["topics"]))  # still within limits on its own


def test_an_unavailable_level_topic_degrades_to_normal() -> None:
    configured, reason = worker.available_levels(
        SPEC,
        LEVELS,
        None,
        ["temp", "pressure"],  # "imu" (detailed only) is offline
    )
    assert (configured, reason) == (None, "recorder_level_topics_unavailable")
    assert worker.available_levels(SPEC, LEVELS, None, ["temp", "pressure", "imu"]) == (
        LEVELS,
        None,
    )


def test_a_degraded_capture_reports_the_reason_and_takes_resets(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    running.recorder_disabled = "recorder_level_topics_unavailable"
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    status = channel.reports[-1]["keys"]["recorder.level"]
    assert status["status"] == "failed" and "recorder_level_topics_unavailable" in status["detail"]
    channel.response = fetched({})
    state.tick()
    assert state.state["pending_resets"] == []  # nothing to undo on a degraded capture
    assert running.commands == []


def test_a_capture_without_levels_takes_reset_commands() -> None:
    assert worker.command("#1 level normal", None, "d1")["type"] == "recorder"
    assert worker.command("#2 max_bytes 0", None, "d1")["type"] == "recorder"
    assert worker.command("#3 level detailed", None, "d1")["type"] == "failed"


def test_an_unsupported_reset_counts_as_done(tmp_path: Path) -> None:
    from bagel_mcp.sink.publish.delivery.runtime import CaptureWithoutLevelsError

    value, running = runtime(tmp_path)
    value.set_level("detailed")
    running.failure_type = CaptureWithoutLevelsError  # the worker's no_levels reply code
    running.fail_prefixes = ("level normal",)
    value.set_level(None)  # does not raise: a capture without levels is at normal
    assert value.recorder["level"] is None


def test_a_reset_is_not_matched_on_message_text(tmp_path: Path) -> None:
    """Round 2, item 4: only the reply code counts, not the error text."""
    value, running = runtime(tmp_path)
    value.set_level("detailed")
    running.failure = "Bagel preparation or activation failed: RecorderUnsupportedError"
    running.fail_prefixes = ("level normal",)
    with pytest.raises(RuntimeFailureError):
        value.set_level(None)
    assert value.recorder["level"] == "detailed"  # not reset: the capture did not confirm


def test_a_capture_without_levels_replies_with_a_distinct_code() -> None:
    import queue

    from bagel_mcp.sink.publish.delivery.runtime import CaptureWithoutLevelsError

    reply = worker.command("#4 level detailed", None, "d1")
    assert reply["code"] == worker.NO_LEVELS and reply["id"] == "4"
    assert "code" not in worker.command("#5 level turbo", recorder_levels.Recorder(LEVELS), "d1")
    running = _live_worker()
    running.events = queue.Queue()
    running.events.put(reply)
    with pytest.raises(CaptureWithoutLevelsError):
        running.wait("recorder", timeout=2, command_id="4")


def test_stop_waits_for_the_reader_before_draining() -> None:
    import threading
    import time

    from bagel_mcp.sink.publish.delivery.runtime import Worker

    stopped = object.__new__(Worker)
    stopped.truncations, stopped._truncations_lock = [], threading.Lock()
    stopped._cache_cleaned = True
    stopped.process = type("P", (), {"poll": lambda self: 0})()

    def late_reader() -> None:
        time.sleep(0.3)  # the last line is still in the pipe when the process ends
        stopped.record_truncation({"type": "truncated", "window_bytes": 9, "max_bytes": 5})

    stopped._reader = threading.Thread(target=late_reader)
    stopped._reader.start()
    stopped.stop()
    assert [e["window_bytes"] for e in stopped.drain_truncations()] == [9]


# Round 2 (P3s on 3b3f6aa) -------------------------------------------------------------


@pytest.mark.parametrize(
    "detailed",
    [
        {"topics": [{}], "min_interval_seconds": 5},  # an unhashable topic entry
        {"topics": [["imu"]], "min_interval_seconds": 5},
        ["topics", "min_interval_seconds"],  # a level that is not a mapping
    ],
)
def test_a_malformed_recorder_section_degrades_instead_of_raising(detailed: object) -> None:
    """Round 2, item 1: TypeError-shaped input degrades like the other P2-C cases."""
    from bagel_mcp.sink.publish.delivery import contract

    spec = {
        "schema": contract.SCHEMA,
        "name": "c",
        "source": "sensors",
        "topics": ["temp"],
        "trigger": {"kind": "periodic", "topic": "temp", "every_seconds": 5},
        "lookback_seconds": 5,
        "output_format": "csv",
    }
    cfg = config({**LEVELS, "detailed": detailed})
    assert worker.plan_levels(spec, cfg, SOURCE) == (None, "recorder_levels_invalid_for_source")


def test_the_reason_code_reaches_both_keys(tmp_path: Path) -> None:
    """Round 2, item 2: a degraded capture explains recorder.level too."""
    value, running = runtime(tmp_path)
    running.recorder_disabled = "recorder_level_topics_unavailable"
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    client(tmp_path, value, channel).tick()
    keys = channel.reports[-1]["keys"]
    for key in ("recorder.level", "recorder.max_bytes"):
        assert keys[key]["status"] == "failed"
        assert "recorder_level_topics_unavailable" in keys[key]["detail"], key
    assert running.commands == []


def test_both_keys_are_unsupported_without_a_recorder_section(tmp_path: Path) -> None:
    """Round 2, item 3: an unsupported cap does not hold the level as failed."""
    value, running = runtime(tmp_path, levels=None)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    client(tmp_path, value, channel).tick()
    keys = channel.reports[-1]["keys"]
    assert keys["recorder.level"]["status"] == "unsupported"
    assert keys["recorder.max_bytes"]["status"] == "unsupported"
    assert running.commands == []


def test_a_refused_cap_reverts_the_level_before_the_cap(tmp_path: Path) -> None:
    """Round 2, item 5: detailed under an older cap, then a valid cap is refused."""
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.commands.clear()
    running.fail_prefixes = ("max_bytes 200",)  # the capture refuses the new cap
    channel.response = fetched({"recorder.level": "detailed", "recorder.max_bytes": 200})
    state.tick()
    assert running.commands == ["level normal", "max_bytes 0"]  # never detailed and uncapped
    assert value.recorder == {"level": None, "max_bytes": None}
    keys = channel.reports[-1]["keys"]
    assert keys["recorder.level"]["status"] == "failed"
    assert keys["recorder.max_bytes"]["status"] == "failed"


def test_the_old_cap_stays_while_the_level_reset_is_pending(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.commands.clear()
    running.fail_prefixes = ("max_bytes 200", "level normal")  # nothing gets through
    channel.response = fetched({"recorder.level": "detailed", "recorder.max_bytes": 200})
    state.tick()
    assert "max_bytes 0" not in running.commands  # still detailed, so the old cap stays
    assert value.recorder["max_bytes"] == 100
    assert "recorder.level" in state.state["pending_resets"]


# Round 3 (5fc2947) ---------------------------------------------------------------------


def test_withdrawing_both_keys_keeps_the_cap_while_the_level_is_stuck(tmp_path: Path) -> None:
    """F3 mirror: the level revert fails, so the cap must not be lifted."""
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.commands.clear()
    running.fail_prefixes = ("level normal",)  # the capture cannot leave detailed yet
    channel.response = fetched({})
    state.tick()
    assert "max_bytes 0" not in running.commands  # still detailed, so still capped
    assert value.recorder == {"level": "detailed", "max_bytes": 100}
    assert set(state.state["pending_resets"]) == {"recorder.level", "recorder.max_bytes"}
    assert desired.LEVEL_NOT_NORMAL in channel.reports[-1]["keys"]["recorder.max_bytes"]["detail"]
    running.fail_prefixes = ()
    state.tick()  # the level gets through first, then the cap is lifted
    assert running.commands[-2:] == ["level normal", "max_bytes 0"]
    assert state.state["pending_resets"] == []


def test_explicit_normal_keeps_the_cap_while_the_level_is_stuck(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.commands.clear()
    running.fail_prefixes = ("level normal",)
    channel.response = fetched({"recorder.level": "normal"})  # cap withdrawn
    state.tick()
    assert "max_bytes 0" not in running.commands
    assert value.recorder["max_bytes"] == 100


def test_a_cap_refused_on_its_first_attempt_is_reverted(tmp_path: Path) -> None:
    """N3: reverted like a later refusal, after the level is at normal."""
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_prefixes = ("max_bytes 200",)  # refused the first time it appears
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 200}))
    state = client(tmp_path, value, channel)
    state.tick()
    assert running.commands == ["level normal", "max_bytes 0"]
    assert state.state["pending_resets"] == []


def test_a_successful_cap_revert_leaves_the_pending_list(tmp_path: Path) -> None:
    """Round-3 nit: the refused-cap path clears its own pending entry on success."""
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.fail_prefixes = ("max_bytes 200", "max_bytes 0")  # refused, revert fails too
    channel.response = fetched({"recorder.level": "detailed", "recorder.max_bytes": 200})
    state.tick()
    assert "recorder.max_bytes" in state.state["pending_resets"]
    # Next document: the start-of-tick retry still fails, the refused-cap revert works.
    running.fail_prefixes = ("max_bytes 300",)
    running.fail_counts = {"max_bytes 0": 1}
    channel.response = fetched({"recorder.level": "detailed", "recorder.max_bytes": 300})
    state.tick()
    assert running.commands[-1] == "max_bytes 0"  # reverted by the refused-cap path
    assert "recorder.max_bytes" not in state.state["pending_resets"]


def test_a_failed_explicit_normal_is_retried_before_its_cap_is_lifted(tmp_path: Path) -> None:
    """Codex on 5e3675d: the guard must hold across ticks, not only within one pass."""
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.commands.clear()
    running.fail_prefixes = ("level normal",)
    channel.response = fetched({"recorder.level": "normal"})  # cap withdrawn
    state.tick()
    state.tick()  # the unchanged document: retries run, the level is still stuck
    assert "max_bytes 0" not in running.commands
    assert value.recorder == {"level": "detailed", "max_bytes": 100}
    assert state.state["pending_resets"][0] == "recorder.level"
    running.fail_prefixes = ()
    state.tick()  # the move to normal goes through first, then the cap is lifted
    assert running.commands[-2:] == ["level normal", "max_bytes 0"]
    assert state.state["pending_resets"] == []
    assert state.state["keys"]["recorder.level"] == {"status": "applied"}
    assert value.recorder == {"level": None, "max_bytes": None}


def test_failed_resets_survive_a_credential_rotation(tmp_path: Path) -> None:
    """Codex on 21cb672: re-pairing must not drop a revert the capture refused."""
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.fail_prefixes = ("level normal",)  # the capture cannot leave detailed yet
    channel.response = fetched({}, generation=2)  # re-paired: an empty document
    state.tick()
    assert "recorder.level" in state.state["pending_resets"]
    assert value.recorder == {"level": "detailed", "max_bytes": 100}  # the cap stays
    running.fail_prefixes = ()
    state.tick()  # retried under the new credential: normal first, then the cap
    assert running.commands[-2:] == ["level normal", "max_bytes 0"]
    assert value.recorder == {"level": None, "max_bytes": None}
    assert state.state["pending_resets"] == []


def test_a_timed_out_apply_is_retried_with_backoff(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_counts = {"level detailed": 2}  # times out twice, then goes through
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    assert channel.reports[-1]["keys"]["recorder.level"]["status"] == "failed"
    state.clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()  # the same document: the failed key is retried, and fails again
    assert running.fail_counts["level detailed"] == 0
    state.tick()  # backing off: not retried yet
    assert running.commands == []
    state.clock.now += 2 * desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert running.commands == ["level detailed"]
    assert channel.reports[-1]["keys"]["recorder.level"] == {"status": "applied"}
    assert sum(len(r["gaps"]) for r in channel.reports) == 1  # one gap, not one per retry
    state.clock.now += desired.MAX_BACKOFF_SECONDS
    state.tick()  # applied: nothing more is sent
    assert running.commands == ["level detailed"]


def test_a_retried_cap_is_installed_before_the_level(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_counts = {"max_bytes 100": 1}  # the cap times out once
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    assert "level detailed" not in running.commands  # held at normal without its cap
    state.clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert running.commands[-2:] == ["max_bytes 100", "level detailed"]
    keys = channel.reports[-1]["keys"]
    assert keys["recorder.level"] == keys["recorder.max_bytes"] == {"status": "applied"}


def test_a_key_that_first_fails_during_a_retry_is_a_gap(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_counts = {"level detailed": 1}  # the level times out once
    channel = Channel(fetched({"recorder.level": "detailed", "recorder.max_bytes": 100}))
    state = client(tmp_path, value, channel)
    state.tick()
    running.fail_counts = {"max_bytes 100": 1}  # the retry is the cap's first failure
    state.clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    gaps = [g["key"] for r in channel.reports for g in r["gaps"]]
    assert gaps.count("recorder.level") == 1  # failed again: no second gap
    assert gaps.count("recorder.max_bytes") == 1  # failed for the first time: a gap


def test_a_new_document_starts_its_retries_at_the_shortest_wait(tmp_path: Path) -> None:
    value, running = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    running.fail_prefixes = ("level ",)
    channel = Channel(fetched({"recorder.level": "detailed"}))
    state = client(tmp_path, value, channel)
    state.tick()
    for _ in range(4):  # the waits grow to 160 s
        state.clock.now += desired.MAX_BACKOFF_SECONDS
        state.tick()
    channel.response = fetched({"recorder.level": "detailed", "labels": ["site-b"]})
    state.tick()  # a new document, applied now, still failing
    running.fail_prefixes = ()
    state.clock.now += desired.MIN_BACKOFF_SECONDS
    state.tick()
    assert running.commands == ["level detailed"]


def test_a_command_during_a_capture_replies_busy_at_once() -> None:
    import threading
    import time

    run_lock = threading.Lock()
    state = recorder_levels.Recorder(LEVELS)
    with run_lock:  # a long capture holds the lock
        started = time.monotonic()
        reply = worker.locked_command("#3 level detailed", state, "d1", run_lock, wait=0.05)
        assert time.monotonic() - started < 1
    assert reply == {"type": "failed", "error": "CaptureBusy", "code": "busy", "id": "3"}
    assert state.level == "normal"  # not applied: a retry is safe
    reply = worker.locked_command("#4 level detailed", state, "d1", run_lock, wait=0.05)
    assert reply["type"] == "recorder" and reply["id"] == "4" and state.level == "detailed"


def test_the_supervisor_never_waits_long_for_a_recorder_reply() -> None:
    from bagel_mcp.sink.publish.delivery import runtime

    assert worker.BUSY_WAIT_SECONDS < runtime.COMMAND_TIMEOUT_SECONDS <= 10


def test_each_event_reaches_stdout_in_one_locked_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Command replies and capture events come from two threads: lines never interleave."""
    writes: list[str] = []

    class Out:
        def write(self, text: str) -> None:
            assert worker._emit_lock.locked()
            writes.append(text)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(worker.sys, "stdout", Out())
    worker.emit({"type": "recorder", "id": "1"})
    assert writes == ['{"type": "recorder", "id": "1"}\n']


def test_a_busy_reply_is_its_own_error_with_a_clear_detail(tmp_path: Path) -> None:
    import queue

    from bagel_mcp.sink.publish.delivery.runtime import REFUSALS, CaptureBusyError, Worker

    running = object.__new__(Worker)
    running.job, running.process, running.events = {"digest": "d1"}, Process(), queue.Queue()
    running.events.put(worker.locked_command("#1 level detailed", None, "d1", _held(), wait=0))
    with pytest.raises(CaptureBusyError, match="not applied: a capture was running"):
        running.wait("recorder", command_id="1")

    value, fake = runtime(tmp_path)
    (tmp_path / "state").mkdir()
    fake.failure_type, fake.failure = CaptureBusyError, REFUSALS["busy"][1]
    fake.fail_counts = {"level detailed": 1}
    channel = Channel(fetched({"recorder.level": "detailed"}))
    client(tmp_path, value, channel).tick()
    status = channel.reports[-1]["keys"]["recorder.level"]
    assert status["status"] == "failed"
    assert status["detail"].startswith("CaptureBusyError: Bagel recorder command not applied")


def _held() -> object:
    import threading

    lock = threading.Lock()
    lock.acquire()
    return lock


def test_each_stop_after_a_raised_cap_is_its_own_truncation() -> None:
    clock = Clock()
    state = recorder_levels.Recorder(LEVELS, clock=clock)
    state.set_level("detailed")
    state.set_max_bytes(100)
    clock.now += 5
    worker.admit(state, "d1")
    state.record(120)
    clock.now += 5
    assert worker.admit(state, "d1")[1]["type"] == "truncated"  # the first gap
    state.set_max_bytes(110)  # raised, but still under the window: the same gap
    clock.now += 5
    assert worker.admit(state, "d1")[1] == {"type": "skipped", "reason": "max_bytes"}
    state.set_max_bytes(200)  # raised past the window: captures resume
    clock.now += 5
    assert worker.admit(state, "d1") == ("detailed", None)
    state.record(90)
    clock.now += 5
    level, event = worker.admit(state, "d1")  # hit again: a second, distinct gap
    assert event == {
        "type": "truncated",
        "digest": "d1",
        "level": "detailed",
        "window_bytes": 210,
        "max_bytes": 200,
    }
    clock.now += 5
    assert worker.admit(state, "d1")[1] == {"type": "skipped", "reason": "max_bytes"}


def test_a_capture_walks_the_release_tree_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    releases = tmp_path / "releases"
    directory, artifacts = releases / "r1", releases / "r1" / "artifacts"
    artifacts.mkdir(parents=True)
    (releases / "r0").mkdir()
    (releases / "r0" / "retained.csv").write_bytes(b"x" * 40)
    (artifacts / "earlier.csv").write_bytes(b"x" * 10)
    walks: list[Path] = []
    real = Path.glob

    def counted(self: Path, pattern: str, *args: object, **kwargs: object) -> object:
        if pattern == "**/*":
            walks.append(self)
        return real(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", counted)
    state = recorder_levels.Recorder(LEVELS)
    state.set_level("detailed")
    seen: list[int | None] = []

    def capture(used: int | None) -> dict:
        seen.append(used)
        (artifacts / "new.csv").write_bytes(b"x" * 25)
        return {"type": "execution", "status": "completed"}

    worker.accounted(state, "detailed", directory, capture)
    assert seen == [50]  # the quota total comes from the same walk as the baseline
    assert state.window_bytes == 25
    assert walks == [releases.resolve(), artifacts.resolve()]  # not three walks

    class Produced:
        def __init__(self) -> None:
            self._produced: list = []

    walks.clear()
    event = worker.capture_once(
        0.0,
        pipeline=Produced(),
        original=lambda *a, **k: None,
        directory=directory,
        job={"digest": "d1"},
        spec={},
        source={},
        quota=50,
        used=50,
    )
    assert event["error"] == "quota_reached" and walks == []  # no walk of its own
