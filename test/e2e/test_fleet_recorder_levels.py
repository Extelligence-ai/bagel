"""In-image end to end: recorder levels on a live managed capture (C2, #364).

Runs the real supervisor runtime and capture worker subprocess against a live
ROS 2 graph through rosbridge, driven by the real desired-state client and a
fake desired channel that validates reports like the fleet service. Covers
per-level pipelines, union subscriptions, a level switch through the worker's
stdin command thread with no restart, and exactly one truncated_at_max_bytes
gap from the recorder.max_bytes cap.

Runs only where ROS 2 and rosbridge are installed (the ROS 2 images).
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("ROS_VERSION") != "2" or shutil.which("ros2") is None,
    reason="needs a ROS 2 image with rosbridge",
)

TOPICS = ["/temp", "/pressure", "/imu"]
CADENCE_SECONDS = 5  # the shortest periodic trigger the capture contract allows
PUBLISHER = """
import rclpy
from std_msgs.msg import Float64

rclpy.init()
node = rclpy.create_node("recorder_levels_e2e")
publishers = [node.create_publisher(Float64, t, 10) for t in {topics!r}]
count = [0.0]

def tick():
    count[0] += 1.0
    for p in publishers:
        p.publish(Float64(data=count[0]))

node.create_timer(0.05, tick)
rclpy.spin(node)
"""


def ros_env() -> dict[str, str]:
    """Return the environment without the test venv: ROS nodes need the system Python."""
    env = dict(os.environ)
    venv = env.pop("VIRTUAL_ENV", None) or str(Path(sys.prefix))
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep) if not p.startswith(venv)
    )
    return env


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(predicate: Callable[[], object], timeout: float, what: str) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGINT)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


@pytest.fixture
def ros_graph(tmp_path: Path) -> Iterator[int]:
    """Start rosbridge and a publisher of three topics; yield the rosbridge port."""
    port = free_port()
    log = (tmp_path / "ros.log").open("w")
    bridge = subprocess.Popen(  # noqa: S603 -- the sourced ROS 2 CLI, local port
        [
            shutil.which("ros2"),
            "launch",
            "rosbridge_server",
            "rosbridge_websocket_launch.xml",
            f"port:={port}",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=ros_env(),
    )
    script = tmp_path / "publisher.py"
    script.write_text(PUBLISHER.format(topics=TOPICS))
    publisher = subprocess.Popen(  # noqa: S603 -- the system ROS 2 Python and a local script
        ["/usr/bin/python3", str(script)],
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=ros_env(),
    )
    try:

        def listening() -> bool:
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", port)) == 0

        try:
            wait_for(listening, 60, "rosbridge")
        except AssertionError:
            log.flush()
            print((tmp_path / "ros.log").read_text()[-4000:], file=sys.stderr)  # noqa: T201
            raise
        time.sleep(3)  # rosapi and the publisher join the graph
        yield port
    finally:
        stop(publisher)
        stop(bridge)
        log.close()


def columns(worker_root: Path, event: dict) -> set[str]:
    [artifact] = [a for a in event["artifacts"] if a["path"].endswith(".csv")]
    with (worker_root / artifact["path"]).open() as f:
        return set(next(csv.reader(f)))


def test_recorder_levels_switch_live_capture_without_restart(  # noqa: PLR0915 -- one scenario
    tmp_path: Path, ros_graph: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink.publish.delivery import contract, desired
    from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime
    from test._fixtures.desired_cloud import DesiredCloud

    # Capture ownership metadata stays inside this test's directory.
    monkeypatch.setenv("FLEET_DELIVERY_DIRECTORY", str(tmp_path / "delivery"))
    sources = tmp_path / "sources.json"
    sources.write_text(
        json.dumps(
            {
                "sources": {
                    "sim": {
                        "sink": "ros2.bridge",
                        "host": "127.0.0.1",
                        "port": ros_graph,
                        "topics": TOPICS,
                    }
                },
                "buffer_bytes_per_topic": 1048576,
                "artifact_quota_bytes": 67108864,
                "recorder": {
                    "levels": {
                        "normal": {"topics": [], "min_interval_seconds": 0},
                        "detailed": {"topics": ["/pressure", "/imu"], "min_interval_seconds": 0},
                    }
                },
            }
        )
    )
    spec = {
        "schema": contract.SCHEMA,
        "name": "recorder_levels_e2e",
        "source": "sim",
        "topics": ["/temp"],
        "trigger": {"kind": "periodic", "topic": "/temp", "every_seconds": CADENCE_SECONDS},
        "lookback_seconds": CADENCE_SECONDS,
        "output_format": "csv",
    }
    job = {
        "tenant_id": "t1",
        "robot_id": "r1",
        "asset_id": "a1",
        "installation_id": "i1",
        "credential_generation": 1,
        "target_id": "target-e2e",
        "revision": 1,
        "spec": spec,
        "digest": contract.digest(spec),
        "runtime": contract.RUNTIME,
    }
    runtime = BagelRuntime(tmp_path / "releases", sources)
    runtime.activate(runtime.prepare(job))
    worker = runtime.worker
    pid = worker.process.pid
    (tmp_path / "state").mkdir()
    cloud = DesiredCloud()
    client = desired.DesiredState(
        tmp_path / "state", cloud, cloud.installation, appliers=desired.appliers_for(runtime)
    )
    seen: set[str] = set()

    def next_capture() -> dict:
        def fresh() -> dict | None:
            event = runtime.execution
            if event.get("event_id") and event["event_id"] not in seen:
                return event
            return None

        event = wait_for(fresh, CADENCE_SECONDS * 4, "a capture")
        seen.add(event["event_id"])
        assert event["status"] == "completed", event
        return event

    try:
        # Every level's topics are subscribed once, at activation.
        assert wait_for(lambda: runtime.digest == job["digest"], 5, "an active capture")

        # Normal level: the capture's own topic only.
        client.tick()
        normal = next_capture()
        assert normal["level"] == "normal"
        assert not any(c.startswith(("/pressure", "/imu")) for c in columns(worker.root, normal))

        # Switch to detailed with a 1-byte cap: the next capture records every
        # level topic, then the cap stops the window exactly once.
        cloud.publish({"recorder.level": "detailed", "recorder.max_bytes": 1})
        client.tick()
        assert cloud.reports[-1]["keys"] == {
            "recorder.level": {"status": "applied"},
            "recorder.max_bytes": {"status": "applied"},
        }
        assert runtime.worker is worker and worker.process.pid == pid
        assert worker.process.poll() is None  # switched in place, no restart
        detailed = next_capture()
        assert detailed["level"] == "detailed"
        recorded = columns(worker.root, detailed)
        assert any(c.startswith("/pressure") for c in recorded)
        assert any(c.startswith("/imu") for c in recorded)

        wait_for(lambda: worker.truncations, CADENCE_SECONDS * 4, "the cap to stop a capture")
        time.sleep(CADENCE_SECONDS * 2.5)  # more triggers arrive while the window stays capped
        truncations = runtime.take_truncations()
        assert len(truncations) == 1, truncations
        desired.record_truncations(client, truncations)
        client.tick()
        gaps = [g for r in cloud.reports for g in r["gaps"]]
        assert [(g["key"], g["kind"]) for g in gaps] == [
            ("recorder.max_bytes", "truncated_at_max_bytes")
        ]

        # Back to normal (the keys leave the document): the same capture resumes.
        cloud.publish({})
        client.tick()
        assert worker.process.pid == pid and worker.process.poll() is None
        resumed = next_capture()
        assert resumed["level"] == "normal"
        assert runtime.take_truncations() == []
        assert cloud.rejected == []
        assert [r["sequence"] for r in cloud.reports] == sorted(
            {r["sequence"] for r in cloud.reports}
        )
    finally:
        runtime.stop()
        if os.environ.get("BAGEL_E2E_EVIDENCE"):
            evidence = {"reports": cloud.reports, "rejected": cloud.rejected, "worker_pid": pid}
            print(json.dumps(evidence, indent=1), file=sys.stderr)  # noqa: T201


def test_a_recorder_section_that_does_not_fit_leaves_the_normal_capture_running(
    tmp_path: Path, ros_graph: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 1, P2-C: an offline detailed-only topic must not stop the capture."""
    from bagel_mcp.sink.publish.delivery import contract, desired
    from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime
    from test._fixtures.desired_cloud import DesiredCloud

    monkeypatch.setenv("FLEET_DELIVERY_DIRECTORY", str(tmp_path / "delivery"))
    sources = tmp_path / "sources.json"
    sources.write_text(
        json.dumps(
            {
                "sources": {
                    "sim": {
                        "sink": "ros2.bridge",
                        "host": "127.0.0.1",
                        "port": ros_graph,
                        # Approved, but nothing publishes it: offline right now.
                        "topics": [*TOPICS, "/offline"],
                    }
                },
                "buffer_bytes_per_topic": 1048576,
                "artifact_quota_bytes": 67108864,
                "recorder": {
                    "levels": {
                        "normal": {"topics": [], "min_interval_seconds": 0},
                        "detailed": {"topics": ["/offline"], "min_interval_seconds": 0},
                    }
                },
            }
        )
    )
    spec = {
        "schema": contract.SCHEMA,
        "name": "recorder_levels_degraded_e2e",
        "source": "sim",
        "topics": ["/temp"],
        "trigger": {"kind": "periodic", "topic": "/temp", "every_seconds": CADENCE_SECONDS},
        "lookback_seconds": CADENCE_SECONDS,
        "output_format": "csv",
    }
    job = {
        "tenant_id": "t1",
        "robot_id": "r1",
        "asset_id": "a1",
        "installation_id": "i1",
        "credential_generation": 1,
        "target_id": "target-degraded-e2e",
        "revision": 1,
        "spec": spec,
        "digest": contract.digest(spec),
        "runtime": contract.RUNTIME,
    }
    runtime = BagelRuntime(tmp_path / "releases", sources)
    runtime.activate(runtime.prepare(job))  # prepares despite the offline level topic
    try:
        worker = runtime.worker
        assert worker.recorder_disabled == "recorder_level_topics_unavailable"

        def completed() -> dict | None:
            event = runtime.execution
            return event if event.get("status") == "completed" else None

        event = wait_for(completed, CADENCE_SECONDS * 4, "a normal capture")
        assert event.get("level", "normal") == "normal"
        (tmp_path / "state").mkdir()
        cloud = DesiredCloud({"recorder.level": "detailed"})
        client = desired.DesiredState(
            tmp_path / "state", cloud, cloud.installation, appliers=desired.appliers_for(runtime)
        )
        client.tick()
        status = cloud.reports[-1]["keys"]["recorder.level"]
        assert status["status"] == "failed"
        assert "recorder_level_topics_unavailable" in status["detail"]
        assert cloud.rejected == []
        assert worker.process.poll() is None  # the capture keeps running at normal
    finally:
        runtime.stop()
