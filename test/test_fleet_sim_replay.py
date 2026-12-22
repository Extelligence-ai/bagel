"""The replay robot (docker/fleet-sim): host-side checks of its replay labels.

A replay robot must never pass for a live one: its name, its own source topic, what its
Bagel streams and what pairing reports all say replay.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import stat
import subprocess
import types

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
FLEET_SIM = ROOT / "docker" / "fleet-sim"


def _replay_robot() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("replay_robot", FLEET_SIM / "replay_robot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay_robot = _replay_robot()


def test_a_replay_robot_is_named_replay() -> None:
    config = replay_robot.settings({"FLEET_SIM_ROBOT": "replay-tb3-001"})
    assert (config.robot, config.rate) == ("replay-tb3-001", 1.0)
    for bad in (
        {},
        {"FLEET_SIM_ROBOT": "sim-tb3-001"},
        {"FLEET_SIM_ROBOT": "tb3-replay-001"},
        {"FLEET_SIM_ROBOT": "replay-tb3 001"},
        {"FLEET_SIM_ROBOT": "replay-tb3-001", "FLEET_SIM_REPLAY_RATE": "0"},
    ):
        with pytest.raises(ValueError):
            replay_robot.settings(bad)


def test_recordings_play_in_recording_order(tmp_path: pathlib.Path) -> None:
    for name in ("b/b_00001.mcap", "b/b_00000.mcap", "a/a_00000.mcap", "a/notes.txt"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"m")
    files = replay_robot.recordings(tmp_path)
    assert [replay_robot.label(tmp_path, p) for p in files] == [
        "a/a_00000.mcap",
        "b/b_00000.mcap",
        "b/b_00001.mcap",
    ]
    single = tmp_path / "a" / "a_00000.mcap"
    assert replay_robot.recordings(single) == [single]
    assert replay_robot.label(single, single) == "a_00000.mcap"
    # Compose mounts a single file as /replay; the host name passed in keeps the label.
    mounted = pathlib.Path("/replay")
    assert replay_robot.label(mounted, mounted, "robot-a_00003.mcap") == "robot-a_00003.mcap"
    named = replay_robot.settings(
        {"FLEET_SIM_ROBOT": "replay-tb3-001", "FLEET_SIM_REPLAY_NAME": "../x/robot-a.mcap"}
    )
    assert named.name == "robot-a.mcap"
    with pytest.raises(ValueError):
        replay_robot.recordings(tmp_path / "empty")


def test_the_replay_source_message_says_replay() -> None:
    config = replay_robot.settings({"FLEET_SIM_ROBOT": "replay-tb3-002"})
    assert replay_robot.source_message(config, "a/a_00000.mcap", 3, 5, 7) == {
        "schema": "bagel.fleet_sim.source.v1",
        "mode": "replay",
        "robot": "replay-tb3-002",
        "session": None,
        "source_recording": "a/a_00000.mcap",
        "loop": 3,
        "utc_ns": 5,
        "sim_ns": 7,
    }


def test_recorded_robot_topics_are_moved_aside() -> None:
    command = replay_robot.play_command(pathlib.Path("/replay/a.mcap"), 2.0)
    assert command[:4] == ["ros2", "bag", "play", "/replay/a.mcap"]
    assert command[command.index("--rate") + 1] == "2.0"
    assert float(command[command.index("--delay") + 1]) >= 1.0  # subscribers match first
    remaps = command[command.index("--remap") + 1 :]
    assert remaps == [
        "/fleet_sim/source:=/fleet_sim/recorded/source",
        "/fleet_sim/nav_event:=/fleet_sim/recorded/nav_event",
    ]


def test_replay_compose_labels_and_isolates_the_robot() -> None:
    compose = yaml.safe_load((FLEET_SIM / "compose.replay.yaml").read_text())
    services = compose["services"]
    replay, bagel = services["replay"], services["bagel"]
    assert replay["command"] == ["/opt/bagel-nav/replay_robot.sh"]
    assert replay["volumes"][0]["read_only"] is True
    assert replay["environment"]["FLEET_SIM_REPLAY_NAME"] == "${FLEET_SIM_REPLAY_NAME:-}"
    env = bagel["environment"]
    assert env["BAGEL_BUILD_ID"] == "fleet-sim-replay"
    live = yaml.safe_load((FLEET_SIM / "compose.yaml").read_text())["services"]["bagel"]
    assert env["FLEET_PAIRING_DEVICE_ENABLED"] == "${FLEET_PAIRING_DEVICE_ENABLED:-true}"
    assert (
        env["FLEET_PAIRING_DEVICE_ENABLED"] == live["environment"]["FLEET_PAIRING_DEVICE_ENABLED"]
    )
    assert env["FLEET_IDENTITY_DIRECTORY"] == "/home/ubuntu/.bagel/identity"
    assert bagel["hostname"].startswith("${FLEET_SIM_ROBOT:?")
    assert "./bagel/startup.replay.yaml:/home/ubuntu/fleet-sim/startup.yaml:ro" in bagel["volumes"]
    assert set(compose["volumes"]) == {"state", "cache"}  # a replay records nothing
    assert all(str(port).startswith("127.0.0.1:") for port in bagel["ports"])
    assert bagel["depends_on"]["replay"]["condition"] == "service_healthy"


def test_the_replay_streams_its_label() -> None:
    from bagel_mcp.sink.publish.config import load_streams

    manifest = yaml.safe_load((FLEET_SIM / "bagel" / "startup.replay.yaml").read_text())
    (entry,) = manifest["subscriptions"]
    assert (entry["host"], entry["port"]) == ("replay", 9090)
    streams = load_streams(manifest)
    assert any(c.topic == "/fleet_sim/source" for c in streams.channels)
    assert all(e.name.startswith("replay_") for e in streams.events)
    topics = {c.topic for c in streams.channels} | {e.topic for e in streams.events}
    assert topics <= set(entry["topics"])


@pytest.fixture
def fake_docker(tmp_path: pathlib.Path) -> tuple[pathlib.Path, dict]:
    """A docker on PATH that logs its arguments and the robot's environment."""
    log = tmp_path / "calls.log"
    script = tmp_path / "docker"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$FLEET_SIM_ROBOT $FLEET_SIM_MCP_PORT $FLEET_SIM_REPLAY_SOURCE $*" >> {log}\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FLEET_SIM_STAGGER_S": "0"}
    return log, env


def _fleet(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 -- our own script
        ["bash", str(FLEET_SIM / "fleet.sh"), *args],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_fleet_replay_names_each_replay_robot(
    fake_docker: tuple[pathlib.Path, dict], tmp_path: pathlib.Path
) -> None:
    log, env = fake_docker
    source = tmp_path / "rec"
    source.mkdir()
    result = _fleet(env, "replay", "2", str(source), "4")
    assert result.returncode == 0, result.stderr
    compose = str(FLEET_SIM / "compose.replay.yaml")
    real = source.resolve()
    assert [line.replace(str(source), str(real)) for line in log.read_text().splitlines()] == [
        f"replay-tb3-004 8504 {real} compose -p tb3replay-004 -f {compose} up -d --no-build",
        f"replay-tb3-005 8505 {real} compose -p tb3replay-005 -f {compose} up -d --no-build",
    ]


def test_fleet_replay_passes_a_single_file_name(
    fake_docker: tuple[pathlib.Path, dict], tmp_path: pathlib.Path
) -> None:
    log, env = fake_docker
    (tmp_path / "docker").write_text(f'#!/bin/sh\necho "[$FLEET_SIM_REPLAY_NAME]" >> {log}\n')
    folder = tmp_path / "rec"
    folder.mkdir()
    single = folder / "sim-tb3-001-x_00003.mcap"
    single.write_bytes(b"m")
    assert _fleet(env, "replay", "1", str(single)).returncode == 0
    assert _fleet(env, "replay", "1", str(folder)).returncode == 0
    assert log.read_text().splitlines() == ["[sim-tb3-001-x_00003.mcap]", "[]"]


def test_fleet_replay_needs_a_source(fake_docker: tuple[pathlib.Path, dict]) -> None:
    log, env = fake_docker
    assert _fleet(env, "replay", "1", "/no/such/recording").returncode != 0
    assert not log.exists()


def test_fleet_replay_code_and_down(fake_docker: tuple[pathlib.Path, dict]) -> None:
    log, env = fake_docker
    assert _fleet(env, "replay-code", "2").returncode == 0
    assert _fleet(env, "replay-down", "1", "2").returncode == 0
    first, second = log.read_text().splitlines()
    assert first.startswith("replay-tb3-002 8502 ")
    assert first.endswith("pairing_device --show")
    assert second.endswith(
        "-p tb3replay-002 -f " + str(FLEET_SIM / "compose.replay.yaml") + " down"
    )


def test_the_replay_holds_every_topic_its_bagel_subscribes_to() -> None:
    manifest = yaml.safe_load((FLEET_SIM / "bagel" / "startup.replay.yaml").read_text())
    (entry,) = manifest["subscriptions"]
    assert set(entry["topics"]) == {replay_robot.SOURCE_TOPIC, *replay_robot.HELD_TOPICS}


def test_hold_topics_creates_one_idle_publisher_per_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    modules = {
        module: types.SimpleNamespace(**{name: f"{module}/{name}"})
        for module, name in replay_robot.HELD_TOPICS.values()
    }
    monkeypatch.setattr("importlib.import_module", modules.__getitem__)
    created = []

    class Node:
        def create_publisher(self, message: str, topic: str, depth: int) -> tuple:
            created.append((message, topic))
            return (message, topic)

    held = replay_robot.hold_topics(Node())
    assert held == created
    assert created == [
        ("nav_msgs.msg/Odometry", "/odom"),
        ("geometry_msgs.msg/PoseWithCovarianceStamped", "/amcl_pose"),
        ("nav2_msgs.msg/CollisionMonitorState", "/collision_monitor_state"),
    ]
