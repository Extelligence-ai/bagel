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

    def command(self, line: str) -> None:
        self.commands.append(line)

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


def test_new_capture_receives_the_desired_level(tmp_path: Path) -> None:
    value, _ = runtime(tmp_path)
    value.set_level("detailed")
    value.set_max_bytes(2048)
    value.worker = FakeWorker()  # a replacement capture activates
    value._push_recorder()
    assert value.worker.commands == ["level detailed", "max_bytes 2048"]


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
    assert running.commands == ["level detailed", "max_bytes 4096"]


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
