"""Run one replay robot: play recorded MCAP through rosbridge, labelled as a replay.

The replay container's command (``replay_robot.sh``). It plays ``FLEET_SIM_REPLAY_DIR``
(default ``/replay``, mounted read-only): one MCAP file, or every ``.mcap`` under a folder
in path order, which for a live robot's recordings is recording order; then starts again,
forever. Each pass is one ``loop``, counted from 1.

So that a replay can never pass for a live robot:

* its name must start with ``replay-`` (``settings`` refuses anything else);
* the recorded ``/fleet_sim/source`` and ``/fleet_sim/nav_event`` are remapped to
  ``/fleet_sim/recorded/source`` and ``/fleet_sim/recorded/nav_event``, so the replay's
  own topics never carry the live robot's labels;
* it publishes its own ``/fleet_sim/source`` (``bagel.fleet_sim.source.v1``) once a wall
  second with ``mode`` "replay", its ``robot`` name, ``session`` null,
  ``source_recording`` (the file being played, relative to the replay folder; for a
  single mounted file, ``FLEET_SIM_REPLAY_NAME``, its name on the host), ``loop``,
  and ``utc_ns`` with ``sim_ns`` (the replayed clock) read together.

Every other topic is played as recorded: message bodies, including the stamps inside
``/rosout`` and the recorded ``/clock``, are the original ones; only receive times are new.
A goal that appears in several loops is told apart by (``source_recording``, ``loop``,
``goal_id``).

Between files and loops the player is restarted, so its topics briefly have no
publisher; the replay holds an idle publisher on each topic its Bagel subscribes to
(``HELD_TOPICS``), so Bagel finds them whenever it starts.

It starts rosbridge on port 9090 and marks the container ready (``/tmp/nav/ready``) once
rosbridge listens and the first file plays. It exits non-zero when a player or rosbridge
fails and 0 on SIGTERM.
"""

from __future__ import annotations

import os
import pathlib
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

WORK = os.environ.get("BAGEL_NAV_WORK", "/tmp/nav")  # noqa: S108 -- the container's /tmp
READY = os.path.join(WORK, "ready")
ROSBRIDGE_PORT = 9090
STARTUP_WALL_S = 60.0
SOURCE_TOPIC = "/fleet_sim/source"
NAV_EVENT_TOPIC = "/fleet_sim/nav_event"
REMAPS = {
    SOURCE_TOPIC: "/fleet_sim/recorded/source",
    NAV_EVENT_TOPIC: "/fleet_sim/recorded/nav_event",
}
SOURCE_SCHEMA = "bagel.fleet_sim.source.v1"
# The player creates its publishers, then waits this long before the first message, so
# subscribers (rosbridge for Bagel) match them and nothing at the start of a file is lost.
PLAY_DELAY_S = 1.0
PREFIX = "replay-"
# Topics the replay's Bagel subscribes to (bagel/startup.replay.yaml) besides its own
# source label, with their types. The replay holds a publisher on each for its whole run
# (it never publishes on them) so they stay discoverable between player processes: Bagel
# lists the bridge's topics once, when it starts, and does not retry.
HELD_TOPICS = {
    "/odom": ("nav_msgs.msg", "Odometry"),
    "/amcl_pose": ("geometry_msgs.msg", "PoseWithCovarianceStamped"),
    "/collision_monitor_state": ("nav2_msgs.msg", "CollisionMonitorState"),
}


def settings(env: dict[str, str] | None = None) -> SimpleNamespace:
    """Read the replay's settings from the environment."""
    env = os.environ if env is None else env
    robot = env.get("FLEET_SIM_ROBOT", "").strip()
    if not robot.startswith(PREFIX) or not all(c.isalnum() or c in "-_" for c in robot):
        raise ValueError(f"a replay robot's FLEET_SIM_ROBOT must start with {PREFIX!r}")
    rate = float(env.get("FLEET_SIM_REPLAY_RATE", "1.0"))
    if not 0 < rate <= 10:  # noqa: PLR2004
        raise ValueError("FLEET_SIM_REPLAY_RATE must be above 0 and at most 10")
    return SimpleNamespace(
        robot=robot,
        root=pathlib.Path(env.get("FLEET_SIM_REPLAY_DIR", "/replay")),
        # A single file is mounted as /replay itself; this keeps its original name.
        name=pathlib.PurePosixPath(env.get("FLEET_SIM_REPLAY_NAME", "").strip()).name,
        rate=rate,
    )


def recordings(root: pathlib.Path) -> list[pathlib.Path]:
    """Return ``root`` if it is a file, else every ``.mcap`` under it in path order."""
    if root.is_file():
        return [root]
    files = sorted(p for p in root.rglob("*.mcap") if p.is_file())
    if not files:
        raise ValueError(f"no .mcap file under {root}")
    return files


def label(root: pathlib.Path, path: pathlib.Path, name: str = "") -> str:
    """Name a played file: its path under the replay folder, else ``name`` or its own."""
    return (name or path.name) if path == root else str(path.relative_to(root))


def source_message(
    config: SimpleNamespace, recording: str, loop: int, utc_ns: int, sim_ns: int
) -> dict:
    """Return the ``/fleet_sim/source`` payload of a replay robot."""
    return {
        "schema": SOURCE_SCHEMA,
        "mode": "replay",
        "robot": config.robot,
        "session": None,
        "source_recording": recording,
        "loop": loop,
        "utc_ns": utc_ns,
        "sim_ns": sim_ns,
    }


def play_command(path: pathlib.Path, rate: float) -> list[str]:
    """``ros2 bag play`` for one file, with the robot's own topics moved aside."""
    remaps = [f"{source}:={target}" for source, target in REMAPS.items()]
    return [
        "ros2", "bag", "play", str(path), "-s", "mcap", "--rate", str(rate),
        "--delay", str(PLAY_DELAY_S), "--disable-keyboard-controls", "--remap", *remaps,
    ]  # fmt: skip


def _log(message: str) -> None:
    sys.stdout.write(f"[replay_robot] {message}\n")
    sys.stdout.flush()


def _listening(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1.0)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _stop(process: subprocess.Popen | None, grace: float) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGINT)
        process.wait(timeout=grace)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.wait()


def _spawn(command: list[str], log_name: str) -> subprocess.Popen:
    with open(os.path.join(WORK, log_name), "ab") as log:
        return subprocess.Popen(  # noqa: S603 -- fixed commands
            command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )


def hold_topics(node: object) -> list[object]:
    """Create a publisher on every ``HELD_TOPICS`` entry; return them."""
    import importlib

    held = []
    for topic, (module, name) in HELD_TOPICS.items():
        message = getattr(importlib.import_module(module), name)
        held.append(node.create_publisher(message, topic, 10))
    return held


def run(config: SimpleNamespace) -> None:
    """Serve rosbridge and replay the recordings until stopped."""
    import json

    import rclpy
    from rclpy.clock import Clock, ClockType
    from rclpy.parameter import Parameter
    from std_msgs.msg import String

    files = recordings(config.root)
    os.makedirs(WORK, exist_ok=True)
    rclpy.init()
    node = rclpy.create_node("bagel_fleet_sim_replay")
    node.set_parameters([Parameter("use_sim_time", Parameter.Type.BOOL, True)])
    publisher = node.create_publisher(String, SOURCE_TOPIC, 10)
    hold_topics(node)  # the node keeps them for its whole life
    state = {"recording": "", "loop": 0}

    def tick() -> None:
        payload = source_message(
            config,
            state["recording"],
            state["loop"],
            time.time_ns(),
            node.get_clock().now().nanoseconds,
        )
        publisher.publish(String(data=json.dumps(payload, sort_keys=True)))

    node.create_timer(1.0, tick, clock=Clock(clock_type=ClockType.STEADY_TIME))
    bridge = player = None
    try:
        bridge = _spawn(
            ["ros2", "launch", "rosbridge_server", "rosbridge_websocket_launch.xml",
             f"port:={ROSBRIDGE_PORT}", "address:=0.0.0.0"],
            "rosbridge.log",
        )  # fmt: skip
        deadline = time.monotonic() + STARTUP_WALL_S
        while not _listening(ROSBRIDGE_PORT):
            if bridge.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("rosbridge did not start")
            time.sleep(0.5)
        _log(f"{config.robot}: replaying {len(files)} file(s) from {config.root}")
        while True:
            state["loop"] += 1
            for path in files:
                state["recording"] = label(config.root, path, config.name)
                _log(f"loop {state['loop']}: playing {state['recording']}")
                player = _spawn(play_command(path, config.rate), "player.log")
                pathlib.Path(READY).touch()
                while player.poll() is None:
                    rclpy.spin_once(node, timeout_sec=0.1)
                    if bridge.poll() is not None:
                        raise RuntimeError("rosbridge stopped")
                if player.returncode != 0:
                    raise RuntimeError(f"ros2 bag play exited {player.returncode}")
    finally:
        pathlib.Path(READY).unlink(missing_ok=True)
        _stop(player, 10)
        _stop(bridge, 10)
        node.destroy_node()
        rclpy.try_shutdown()


def main() -> int:
    """Run from the container's command."""

    def terminate(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        run(settings())
    except KeyboardInterrupt:
        _log("stopped")
        return 0
    except Exception as error:
        sys.stdout.write(f"error: {type(error).__name__}: {error}\n")
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
