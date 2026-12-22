"""The live simulated fleet robot (docker/fleet-sim): host-side checks.

The images themselves are exercised by hand (see docker/fleet-sim/README.md); these tests
hold the pieces that decide identity, pairing and disk use: the recording cap, the
robot settings, the compose wiring, the startup manifest and fleet.sh's naming.
"""

from __future__ import annotations

import datetime
import importlib.util
import os
import pathlib
import random
import stat
import subprocess
import types

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
FLEET_SIM = ROOT / "docker" / "fleet-sim"


def _live_robot() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("live_robot", FLEET_SIM / "live_robot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


live_robot = _live_robot()


def _segment(path: pathlib.Path, size: int, age: int) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    when = 1_700_000_000 - age
    os.utime(path, (when, when))
    return path


def test_prune_deletes_oldest_segments_first(tmp_path: pathlib.Path) -> None:
    old = _segment(tmp_path / "r-1" / "r-1_0.mcap", 100, age=300)
    (tmp_path / "r-1" / "metadata.yaml").write_text("x")
    mid = _segment(tmp_path / "r-2" / "r-2_0.mcap", 100, age=200)
    new = _segment(tmp_path / "r-2" / "r-2_1.mcap", 100, age=100)

    assert live_robot.prune(tmp_path, 250) == [old]
    assert not (tmp_path / "r-1").exists()  # emptied folder removed with its metadata
    assert mid.exists() and new.exists()
    assert live_robot.prune(tmp_path, 250) == []


def test_prune_never_deletes_the_segment_being_written(tmp_path: pathlib.Path) -> None:
    older = _segment(tmp_path / "r-1" / "r-1_0.mcap", 10, age=20)
    current = _segment(tmp_path / "r-1" / "r-1_1.mcap", 1000, age=1)

    assert live_robot.prune(tmp_path, 100) == [older]
    assert current.exists()
    assert (tmp_path / "r-1").exists()


def test_settings_validate_and_derive_a_stable_seed(tmp_path: pathlib.Path) -> None:
    env = {"FLEET_SIM_ROBOT": "sim-tb3-007", "FLEET_SIM_RECORD_DIR": str(tmp_path)}
    first, again = live_robot.settings(env), live_robot.settings(env)
    assert first.seed == again.seed
    assert first.max_bytes == 4 << 30 and first.segment_s == 300
    assert live_robot.settings({**env, "FLEET_SIM_SEED": "7"}).seed == 7
    for bad in ({}, {"FLEET_SIM_ROBOT": "a b"}, {**env, "FLEET_SIM_RECORD_MAX_BYTES": "0"}):
        with pytest.raises(ValueError):
            live_robot.settings(bad)


def test_session_folder_names_the_robot_and_utc_start(tmp_path: pathlib.Path) -> None:
    start = datetime.datetime(2026, 12, 22, 9, 5, 7, tzinfo=datetime.timezone.utc)
    folder = live_robot.session_dir(tmp_path, "sim-tb3-001", start)
    assert folder == tmp_path / "sim-tb3-001-20261222T090507Z"


def test_next_waypoint_always_moves() -> None:
    rng = random.Random(3)  # noqa: S311 -- waypoint choice, not secrets
    for current in range(len(live_robot.WAYPOINTS)):
        for _ in range(20):
            assert live_robot.next_waypoint(rng, current) != current


def _compose() -> dict:
    return yaml.safe_load((FLEET_SIM / "compose.yaml").read_text())


def test_bagel_pairs_with_its_own_persistent_identity() -> None:
    services = _compose()["services"]
    bagel = services["bagel"]
    env = bagel["environment"]
    assert env["FLEET_PAIRING_DEVICE_ENABLED"] == "${FLEET_PAIRING_DEVICE_ENABLED:-true}"
    assert env["FLEET_ENROLL_URL"] == "${FLEET_ENROLL_URL:-}"
    assert "FLEET_ENROLL_TOKEN" not in env
    # The identity directory sits on the per-project state volume.
    assert env["FLEET_IDENTITY_DIRECTORY"] == "/home/ubuntu/.bagel/identity"
    assert "state:/home/ubuntu/.bagel" in bagel["volumes"]
    assert set(_compose()["volumes"]) == {"state", "cache", "recordings"}
    # The robot's name is its hostname, which pairing reports in its discovery.
    assert bagel["hostname"].startswith("${FLEET_SIM_ROBOT:?")
    assert bagel["depends_on"]["sim"]["condition"] == "service_healthy"
    assert bagel["depends_on"]["volume-init"]["condition"] == "service_completed_successfully"
    assert all(str(port).startswith("127.0.0.1:") for port in bagel["ports"])
    assert "recordings:/home/ubuntu/data/recordings:ro" in bagel["volumes"]


def test_images_default_to_amd64_and_build_jazzy_from_this_tree() -> None:
    services = _compose()["services"]
    for name in ("sim", "bagel", "volume-init"):
        assert services[name]["platform"] == "${FLEET_SIM_PLATFORM:-linux/amd64}"
    build = services["bagel"]["build"]
    assert build["dockerfile"] == "docker/Dockerfile.ros2"
    assert build["args"]["ROS_DISTRO"] == "jazzy"
    assert build["args"]["BAGEL_FLEET"] == "true"
    assert (FLEET_SIM / build["context"] / build["dockerfile"]).is_file()


def test_the_identity_volume_is_made_bagels_own() -> None:
    init = _compose()["services"]["volume-init"]
    script = init["command"][0]
    assert "install -d -o 1000 -g 1000 -m 0700 /state/identity" in script
    assert "chmod 0700 /state" in script


def test_simulator_image_copies_the_sample_and_reports_readiness() -> None:
    dockerfile = (FLEET_SIM / "Dockerfile").read_text()
    assert "ros-jazzy-rosbridge-server" in dockerfile
    assert "HEALTHCHECK" in dockerfile and "/tmp/nav/ready" in dockerfile  # noqa: S108 -- container path
    for line in dockerfile.splitlines():
        for word in line.split():
            if word.startswith("docker/") and line.startswith(("COPY", "     ")):
                assert (ROOT / word).exists(), word
    nav = (ROOT / "docker" / "nav-sim" / "tb3" / "Dockerfile").read_text()
    base = [line for line in nav.splitlines() if line.startswith("FROM ")]
    assert base == [line for line in dockerfile.splitlines() if line.startswith("FROM ")]


def test_startup_manifest_is_valid_for_bagel() -> None:
    from bagel_mcp.di.types.topic_sink import TopicSink
    from bagel_mcp.sink.publish.config import load_streams

    manifest = yaml.safe_load((FLEET_SIM / "bagel" / "startup.yaml").read_text())
    (entry,) = manifest["subscriptions"]
    assert TopicSink(entry["sink"]) is TopicSink.ROS2_BRIDGE
    assert (entry["host"], entry["port"]) == ("sim", 9090)
    streams = load_streams(manifest)
    topics = {c.topic for c in streams.channels} | {e.topic for e in streams.events}
    assert topics <= set(entry["topics"])  # one subscription covers every stream (ruling A)


@pytest.fixture
def fake_docker(tmp_path: pathlib.Path) -> tuple[pathlib.Path, dict]:
    """A docker on PATH that logs its arguments and the robot's environment."""
    log = tmp_path / "calls.log"
    script = tmp_path / "docker"
    script.write_text(
        f'#!/bin/sh\necho "$FLEET_SIM_ROBOT $FLEET_SIM_SEED $FLEET_SIM_MCP_PORT $*" >> {log}\n'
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


def test_fleet_up_gives_each_robot_its_own_project_name_seed_and_port(
    fake_docker: tuple[pathlib.Path, dict],
) -> None:
    log, env = fake_docker
    result = _fleet(env, "up", "2", "9")
    assert result.returncode == 0, result.stderr
    compose = str(FLEET_SIM / "compose.yaml")
    assert log.read_text().splitlines() == [
        f"sim-tb3-009 9 8109 compose -p tb3fleet-009 -f {compose} up -d --no-build",
        f"sim-tb3-010 10 8110 compose -p tb3fleet-010 -f {compose} up -d --no-build",
    ]


def test_fleet_code_runs_bagels_show_command(fake_docker: tuple[pathlib.Path, dict]) -> None:
    log, env = fake_docker
    assert _fleet(env, "code", "3").returncode == 0
    assert (
        log.read_text()
        .strip()
        .endswith("exec bagel uv run python -m bagel_mcp.sink.publish.pairing_device --show")
    )


def test_fleet_down_keeps_volumes(fake_docker: tuple[pathlib.Path, dict]) -> None:
    log, env = fake_docker
    assert _fleet(env, "down", "1", "4").returncode == 0
    assert (
        log.read_text()
        .strip()
        .endswith("-p tb3fleet-004 -f " + str(FLEET_SIM / "compose.yaml") + " down")
    )


def test_fleet_refuses_bad_robot_numbers(fake_docker: tuple[pathlib.Path, dict]) -> None:
    log, env = fake_docker
    for args in (("up", "0"), ("up", "x"), ("code", "1000"), ("nope",), ()):
        assert _fleet(env, *args).returncode != 0
    assert not log.exists()


def test_pad_segments_renames_closed_segments_in_order(tmp_path: pathlib.Path) -> None:
    session = tmp_path / "sim-tb3-001-20261222T090507Z"
    session.mkdir()
    for index in (0, 1, 2, 10):
        (session / f"{session.name}_{index}.mcap").write_bytes(b"m")
    (session / "metadata.yaml").write_text("x")
    (session / "other_3.mcap").write_bytes(b"m")  # not this session's: left alone

    live_robot.pad_segments(session, closed=False)
    names = sorted(p.name for p in session.iterdir())
    assert names == [
        "metadata.yaml",
        "other_3.mcap",
        f"{session.name}_00000.mcap",
        f"{session.name}_00001.mcap",
        f"{session.name}_00002.mcap",
        f"{session.name}_10.mcap",  # still being written
    ]
    live_robot.pad_segments(session, closed=True)
    names = sorted(p.name for p in session.iterdir() if p.name.startswith(session.name))
    assert names[-1] == f"{session.name}_00010.mcap"
    assert names == sorted(names, key=lambda n: int(n.rsplit("_", 1)[1].split(".")[0]))
    assert not (session / "metadata.yaml").exists()
    assert live_robot.pad_segments(tmp_path / "missing", closed=True) == []


def test_source_message_pairs_utc_and_sim_time() -> None:
    config = live_robot.settings({"FLEET_SIM_ROBOT": "sim-tb3-002"})
    message = live_robot.source_message(config, "sim-tb3-002-20261222T090507Z", 5, 7)
    assert message == {
        "schema": "bagel.fleet_sim.source.v1",
        "mode": "live",
        "robot": "sim-tb3-002",
        "session": "sim-tb3-002-20261222T090507Z",
        "source_recording": None,
        "loop": None,
        "utc_ns": 5,
        "sim_ns": 7,
    }


def test_nav_events_carry_the_goal_and_a_known_result() -> None:
    config = live_robot.settings({"FLEET_SIM_ROBOT": "sim-tb3-002"})
    event = live_robot.nav_event(
        "terminal", config, "s", "ab" * 16, 1, (10, 20), result="canceled", sim_started_ns=3
    )
    assert event["schema"] == "bagel.fleet_sim.nav_event.v1"
    assert event["goal"] == list(live_robot.WAYPOINTS[1])
    assert (event["goal_id"], event["sim_ns"], event["utc_ns"]) == ("ab" * 16, 10, 20)
    assert event["result"] == "canceled" and event["sim_started_ns"] == 3
    with pytest.raises(ValueError):
        live_robot.nav_event("terminal", config, "s", "g", 1, (0, 0))
    with pytest.raises(ValueError):
        live_robot.nav_event("terminal", config, "s", "g", 1, (0, 0), result="lost")
    with pytest.raises(ValueError):
        live_robot.nav_event("started", config, "s", "g", 1, (0, 0))


def test_the_recorder_must_hold_the_robots_own_topics_before_the_first_goal() -> None:
    assert {"/fleet_sim/source", "/fleet_sim/nav_event"} <= set(live_robot.REQUIRED_SUBSCRIPTIONS)
    log = "\n".join(
        f"[INFO] [rosbag2_recorder]: Subscribed to topic '{t}'" for t in ("/clock", "/tf", "/scan")
    )
    assert live_robot.missing_subscriptions(log, live_robot.REQUIRED_SUBSCRIPTIONS) == [
        "/fleet_sim/source",
        "/fleet_sim/nav_event",
    ]
    log += "\nSubscribed to topic '/fleet_sim/source'\nSubscribed to topic '/fleet_sim/nav_event'"
    assert live_robot.missing_subscriptions(log, live_robot.REQUIRED_SUBSCRIPTIONS) == []


class _Publisher:
    def __init__(self, matched_after: int) -> None:
        self.calls, self.matched_after = 0, matched_after

    def get_subscription_count(self) -> int:
        self.calls += 1
        return int(self.calls > self.matched_after)


def test_wait_matched_spins_until_every_publisher_has_a_subscriber() -> None:
    spins = []
    publishers = {"/a": _Publisher(0), "/b": _Publisher(3)}
    live_robot.wait_matched(publishers, lambda: spins.append(1), deadline=10, clock=lambda: 0)
    assert len(spins) == 3


def test_wait_matched_gives_up_at_the_deadline() -> None:
    times = iter(range(100))
    with pytest.raises(RuntimeError, match="/never"):
        live_robot.wait_matched(
            {"/never": _Publisher(10**6)}, lambda: None, deadline=5, clock=lambda: next(times)
        )


def test_watchdog_tells_a_stalled_simulation_from_a_slow_one() -> None:
    dog = live_robot.Watchdog(sim_ns=100, wall=0.0, limit=60.0)
    assert not dog.stalled(100, 59.0)
    assert not dog.stalled(101, 59.5)  # slow, but moving: the clock restarts
    assert not dog.stalled(101, 119.0)
    assert dog.stalled(101, 120.0)


def test_prune_follows_recording_order_not_modification_times(tmp_path: pathlib.Path) -> None:
    # A wall-clock step backwards: the open segment looks older than the closed ones.
    session = tmp_path / "sim-tb3-001-20261222T090000Z"
    older = tmp_path / "sim-tb3-001-20261222T080000Z"
    first = _segment(older / f"{older.name}_00000.mcap", 100, age=1)
    closed = _segment(session / f"{session.name}_00000.mcap", 100, age=2)
    writing = _segment(session / f"{session.name}_1.mcap", 100, age=500)

    deleted = live_robot.prune(tmp_path, 100, active=session)

    assert deleted == [first, closed]
    assert writing.exists()
    assert live_robot.open_segment(session) == writing


def test_prune_protects_the_active_segment_even_when_it_sorts_first(
    tmp_path: pathlib.Path,
) -> None:
    session = tmp_path / "a-session"
    later = tmp_path / "z-session"
    writing = _segment(session / f"{session.name}_3.mcap", 100, age=0)
    other = _segment(later / f"{later.name}_00000.mcap", 100, age=0)

    assert live_robot.prune(tmp_path, 0, active=session) == [other]
    assert writing.exists()
    assert live_robot.open_segment(tmp_path / "missing") is None
