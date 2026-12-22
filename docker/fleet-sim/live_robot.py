"""Run one live simulated robot: the TurtleBot3 sample stack, patrolling without end.

The container's command (``live_robot.sh``). In order:

1. launch Gazebo (headless), the robot, the bridge and Nav2 with the sample's baseline
   params (``sample.launch.py`` and ``Trial`` from ``run_sample.py``), the robot spawned at
   a waypoint chosen by the seed, and wait until Nav2 is active and AMCL has a pose;
2. create the robot's own publishers, then start ``ros2 bag record`` on sim time into
   ``FLEET_SIM_RECORD_DIR/<robot>-<UTC start>/``, split into MCAP segments of
   ``FLEET_SIM_SEGMENT_S`` seconds, and wait until it has subscribed to the simulator's
   topics and to the robot's own, matched with its publishers, so the first goal's
   events are recorded;
3. start rosbridge on port 9090 (with rosapi, which Bagel's ``ros2.bridge`` sink needs) and
   mark the container ready (``/tmp/nav/ready``, read by the healthcheck);
4. patrol: send a NavigateToPose goal to another waypoint and cancel it after
   ``GOAL_LIMIT_SIM_S`` sim seconds (exiting if a process stops or sim time stalls for
   ``STALL_WALL_S`` wall seconds), while a housekeeping thread gives closed segments
   zero-padded names and deletes the oldest whenever the recordings exceed
   ``FLEET_SIM_RECORD_MAX_BYTES`` (checked every ``HOUSEKEEPING_S`` seconds).

Two topics of its own are recorded with the rest, both ``std_msgs/msg/String`` holding
one JSON object:

* ``/fleet_sim/source`` (``bagel.fleet_sim.source.v1``), once a sim second: ``mode``
  ("live"), ``robot``, ``session`` (the recording folder), ``source_recording`` and
  ``loop`` (null here; set by a replay robot), and ``utc_ns`` with ``sim_ns`` read
  together, so every segment holds paired UTC and sim-time anchors.
* ``/fleet_sim/nav_event`` (``bagel.fleet_sim.nav_event.v1``): ``event`` "accepted" for
  each accepted goal and exactly one ``event`` "terminal" for every goal sent, with
  ``result`` succeeded, aborted, canceled (the time limit) or rejected. Both carry
  ``goal_id`` (the action goal UUID, 32 hex), ``robot``, ``session``, ``waypoint``,
  ``goal`` [x, y, yaw], ``sim_ns`` and ``utc_ns``; the terminal one adds
  ``sim_started_ns``. Goals can be counted from these without decoding the action topics.

Segments: rosbag2 names them ``<folder>_<n>.mcap``; closed ones become
``<folder>_<nnnnn>.mcap`` (five digits) so names sort in recording order, and rosbag2's
``metadata.yaml``, which would name the old files, is removed when the recorder stops.
Each MCAP segment is self-contained.

It exits non-zero when the stack, the recorder or rosbridge stops (the compose restart
policy starts it again, in a new recording folder), and on SIGTERM stops the recorder
first so the open segment is closed with its footer.
"""

from __future__ import annotations

import datetime
import hashlib
import os
import pathlib
import random
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace

HOME = os.environ.get("BAGEL_NAV_HOME", "/opt/bagel-nav")
WORK = os.environ.get("BAGEL_NAV_WORK", "/tmp/nav")  # noqa: S108 -- the container's /tmp
READY = os.path.join(WORK, "ready")
ROSBRIDGE_PORT = 9090
GOAL_LIMIT_SIM_S = 120.0
# A goal whose sim clock has not moved for this long (wall seconds) means the simulator
# stalled: the robot exits so the restart policy recovers it.
STALL_WALL_S = 60.0
HOUSEKEEPING_S = 5.0
STARTUP_WALL_S = 60.0
SOURCE_TOPIC = "/fleet_sim/source"
NAV_EVENT_TOPIC = "/fleet_sim/nav_event"
SOURCE_SCHEMA = "bagel.fleet_sim.source.v1"
NAV_EVENT_SCHEMA = "bagel.fleet_sim.nav_event.v1"
PAD = 5
# The recorder must hold these before the first goal, so no event of it is missed.
REQUIRED_SUBSCRIPTIONS = ("/clock", "/tf", "/scan", SOURCE_TOPIC, NAV_EVENT_TOPIC)
_SEGMENT = re.compile(r"^(?P<stem>.+)_(?P<index>[0-9]+)\.mcap$")
# Free poses (x, y, yaw) in the sandbox map, from the nav tuning scenarios.
WAYPOINTS = (
    (-2.0, -0.5, 0.0),
    (1.5, 0.5, 0.0),
    (-0.6, -1.7, 0.0),
    (1.8, -0.5, 1.57),
)


def settings(env: dict[str, str] | None = None) -> SimpleNamespace:
    """Read the robot's settings from the environment."""
    env = os.environ if env is None else env
    robot = env.get("FLEET_SIM_ROBOT", "").strip()
    if not robot or not all(c.isalnum() or c in "-_" for c in robot):
        raise ValueError("FLEET_SIM_ROBOT must be set to letters, digits, '-' or '_'")
    seed = env.get("FLEET_SIM_SEED", "").strip()
    max_bytes = int(env.get("FLEET_SIM_RECORD_MAX_BYTES", str(4 << 30)))
    segment_s = int(env.get("FLEET_SIM_SEGMENT_S", "300"))
    if max_bytes <= 0 or segment_s <= 0:
        raise ValueError("FLEET_SIM_RECORD_MAX_BYTES and FLEET_SIM_SEGMENT_S must be positive")
    return SimpleNamespace(
        robot=robot,
        seed=int(seed) if seed else int(hashlib.sha256(robot.encode()).hexdigest()[:8], 16),
        record_dir=pathlib.Path(env.get("FLEET_SIM_RECORD_DIR", "/recordings")),
        max_bytes=max_bytes,
        segment_s=segment_s,
    )


def session_dir(root: pathlib.Path, robot: str, now: datetime.datetime) -> pathlib.Path:
    """``<root>/<robot>-<UTC start>``: one folder per recorder start."""
    return root / f"{robot}-{now.astimezone(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"


def _recording_order(path: pathlib.Path) -> tuple[str, int, str]:
    """Sort key: the session folder (named by its UTC start), then the segment index."""
    match = _SEGMENT.match(path.name)
    index = int(match["index"]) if match and match["stem"] == path.parent.name else -1
    return (path.parent.name, index, path.name)


def open_segment(session: pathlib.Path | None) -> pathlib.Path | None:
    """Return the session's highest-index segment: the one the recorder is writing."""
    if session is None or not session.is_dir():
        return None
    found = [p for p in session.glob("*.mcap") if _recording_order(p)[1] >= 0]
    return max(found, key=_recording_order, default=None)


def prune(
    root: pathlib.Path, max_bytes: int, active: pathlib.Path | None = None
) -> list[pathlib.Path]:
    """Delete the oldest MCAP segments until the rest fit in ``max_bytes``.

    Oldest means first in recording order (session folder, then segment index), never
    by modification time, which a wall-clock step could reorder. The segment being
    written (the highest index in the ``active`` session; without one, the last segment
    of all) is never deleted, so it alone may exceed the cap. Folders left with no
    segment are removed. Returns the deleted files.
    """
    segments = []
    for path in root.glob("*/*.mcap"):
        try:
            segments.append((_recording_order(path), path, path.stat().st_size))
        except FileNotFoundError:
            continue
    segments.sort()
    protected = open_segment(active) if active is not None else None
    if protected is None and active is None and segments:
        protected = segments[-1][1]
    total = sum(size for _, _, size in segments)
    deleted = []
    for _, path, size in segments:
        if total <= max_bytes:
            break
        if path == protected:
            continue
        path.unlink(missing_ok=True)
        deleted.append(path)
        total -= size
    for folder in {p.parent for p in deleted}:
        if not any(folder.glob("*.mcap")):
            for leftover in folder.iterdir():
                leftover.unlink()
            folder.rmdir()
    return deleted


def pad_segments(session: pathlib.Path, *, closed: bool) -> list[pathlib.Path]:
    """Rename ``<folder>_<n>.mcap`` to ``<folder>_<nnnnn>.mcap``; return the new paths.

    While recording (``closed`` false) the highest index is the open segment and keeps its
    name. Once the recorder has stopped, every segment is renamed and ``metadata.yaml``,
    which names the old files, is removed.
    """
    if not session.is_dir():
        return []
    found = []
    for path in session.iterdir():
        match = _SEGMENT.match(path.name)
        if match and match["stem"] == session.name:
            found.append((int(match["index"]), path))
    found.sort()
    if not closed:
        found = found[:-1]
    renamed = []
    for index, path in found:
        target = session / f"{session.name}_{index:0{PAD}d}.mcap"
        if path != target:
            path.rename(target)
            renamed.append(target)
    if closed:
        (session / "metadata.yaml").unlink(missing_ok=True)
    return renamed


def source_message(config: SimpleNamespace, session: str, utc_ns: int, sim_ns: int) -> dict:
    """Return the ``/fleet_sim/source`` payload of a live robot."""
    return {
        "schema": SOURCE_SCHEMA,
        "mode": "live",
        "robot": config.robot,
        "session": session,
        "source_recording": None,
        "loop": None,
        "utc_ns": utc_ns,
        "sim_ns": sim_ns,
    }


def nav_event(  # noqa: PLR0913 -- one flat event
    event: str,
    config: SimpleNamespace,
    session: str,
    goal_id: str,
    waypoint: int,
    times: tuple[int, int],
    **extra: object,
) -> dict:
    """Return a ``/fleet_sim/nav_event`` payload; ``times`` is (sim_ns, utc_ns)."""
    if event not in ("accepted", "terminal"):
        raise ValueError(event)
    if event == "terminal" and extra.get("result") not in (
        "succeeded",
        "aborted",
        "canceled",
        "rejected",
    ):
        raise ValueError("a terminal event needs a result")
    return {
        "schema": NAV_EVENT_SCHEMA,
        "event": event,
        "robot": config.robot,
        "session": session,
        "goal_id": goal_id,
        "waypoint": waypoint,
        "goal": list(WAYPOINTS[waypoint]),
        "sim_ns": times[0],
        "utc_ns": times[1],
        **extra,
    }


def missing_subscriptions(recorder_log: str, topics: tuple[str, ...]) -> list[str]:
    """Return the topics the recorder's log does not yet report as subscribed."""
    return [t for t in topics if f"Subscribed to topic '{t}'" not in recorder_log]


def wait_matched(
    publishers: dict[str, object],
    spin: object,
    deadline: float,
    clock: object = time.monotonic,
) -> None:
    """Spin until every publisher has a matched subscription, or raise at ``deadline``."""
    while True:
        unmatched = [name for name, p in publishers.items() if p.get_subscription_count() < 1]
        if not unmatched:
            return
        if clock() > deadline:
            raise RuntimeError(f"no subscriber matched {', '.join(unmatched)}")
        spin()


class Watchdog:
    """Tell a stalled simulation from a slow one while a goal runs."""

    def __init__(self, sim_ns: int, wall: float, limit: float = STALL_WALL_S) -> None:
        """Start watching at this sim time and wall time."""
        self.sim_ns, self.wall, self.limit = sim_ns, wall, limit

    def stalled(self, sim_ns: int, wall: float) -> bool:
        """Return whether sim time has not advanced for ``limit`` wall seconds."""
        if sim_ns > self.sim_ns:
            self.sim_ns, self.wall = sim_ns, wall
            return False
        return wall - self.wall > self.limit


def next_waypoint(rng: random.Random, current: int) -> int:
    """Any waypoint but the current one."""
    return rng.choice([i for i in range(len(WAYPOINTS)) if i != current])


def _log(message: str) -> None:
    sys.stdout.write(f"[live_robot] {message}\n")
    sys.stdout.flush()


def _spin(node: object, seconds: float) -> None:
    import rclpy

    rclpy.spin_once(node, timeout_sec=seconds)


def _listening(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1.0)
        return probe.connect_ex(("127.0.0.1", port)) == 0


class LiveRobot:
    """The stack, recorder and rosbridge of one robot."""

    def __init__(self, config: SimpleNamespace) -> None:
        """Keep the settings; nothing starts yet."""
        sys.path.insert(0, HOME)
        import run_sample

        self.run_sample = run_sample
        self.config = config
        self.rng = random.Random(config.seed)  # noqa: S311 -- waypoint choice, not secrets
        self.at = self.rng.randrange(len(WAYPOINTS))
        x, y, yaw = WAYPOINTS[self.at]
        route = f"{x},{y},{yaw};{x},{y},{yaw}"
        args = SimpleNamespace(
            params=os.path.join(HOME, "nav2_params.yaml"),
            world="tb3_sandbox",
            route=route,
            seed=config.seed,
        )
        self.trial = run_sample.Trial(args)
        self.recorder: subprocess.Popen | None = None
        self.bridge: subprocess.Popen | None = None
        self.session: pathlib.Path | None = None

    def _spawn(self, command: list[str], log_name: str) -> subprocess.Popen:
        with open(os.path.join(WORK, log_name), "wb") as log:
            return subprocess.Popen(  # noqa: S603 -- fixed commands
                command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
            )

    def record(self, navigator: object) -> None:
        """Start the recorder in a new session folder and wait until it has subscribed.

        The robot's own publishers exist already (``publishers``), so the recorder finds
        them at once; the wait covers them as well as the simulator's topics.
        """
        self.config.record_dir.mkdir(parents=True, exist_ok=True)
        self.session = session_dir(
            self.config.record_dir, self.config.robot, datetime.datetime.now(datetime.timezone.utc)
        )
        command = [
            "ros2", "bag", "record", "--use-sim-time", "-s", "mcap",
            "--include-hidden-topics", "-o", str(self.session),
            "--max-bag-duration", str(self.config.segment_s),
            "--qos-profile-overrides-path", os.path.join(HOME, "recorder_qos.yaml"),
            "--topics", *self.run_sample.TOPICS, SOURCE_TOPIC, NAV_EVENT_TOPIC,
        ]  # fmt: skip
        self.recorder = self._spawn(command, "recorder.log")
        log_path = os.path.join(WORK, "recorder.log")
        deadline = time.monotonic() + STARTUP_WALL_S
        while True:
            text = self.run_sample._tail(log_path, 1 << 16)
            missing = missing_subscriptions(text, REQUIRED_SUBSCRIPTIONS)
            if not missing:
                break
            if self.recorder.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"the recorder did not subscribe to {missing}: {text[-600:]}")
            _spin(navigator, 0.2)
        # The log line means the recorder created its subscription; wait for DDS to match
        # it with ours too, so the first message published is the first one recorded.
        wait_matched(
            {SOURCE_TOPIC: self.source, NAV_EVENT_TOPIC: self.events},
            lambda: _spin(navigator, 0.1),
            time.monotonic() + STARTUP_WALL_S,
        )
        _log(f"recording into {self.session}")

    def serve(self) -> None:
        """Start rosbridge (with rosapi) and wait until it listens."""
        command = [
            "ros2", "launch", "rosbridge_server", "rosbridge_websocket_launch.xml",
            f"port:={ROSBRIDGE_PORT}", "address:=0.0.0.0",
        ]  # fmt: skip
        self.bridge = self._spawn(command, "rosbridge.log")
        deadline = time.monotonic() + STARTUP_WALL_S
        while not _listening(ROSBRIDGE_PORT):
            if self.bridge.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("rosbridge did not start")
            time.sleep(0.5)
        _log(f"rosbridge listening on {ROSBRIDGE_PORT}")

    def publishers(self, navigator: object) -> None:
        """Create the robot's own publishers, before the recorder starts."""
        from std_msgs.msg import String

        self.source = navigator.create_publisher(String, SOURCE_TOPIC, 10)
        self.events = navigator.create_publisher(String, NAV_EVENT_TOPIC, 10)

    def announce(self, navigator: object) -> None:
        """Publish ``/fleet_sim/source`` once a sim second from now on."""
        import json

        from std_msgs.msg import String

        clock = navigator.get_clock()

        def tick() -> None:
            payload = source_message(
                self.config, self.session.name, time.time_ns(), clock.now().nanoseconds
            )
            self.source.publish(String(data=json.dumps(payload, sort_keys=True)))

        self.timer = navigator.create_timer(1.0, tick)

    def emit(
        self, navigator: object, event: str, goal_id: str, waypoint: int, **extra: object
    ) -> None:
        """Publish one ``/fleet_sim/nav_event``."""
        import json

        from std_msgs.msg import String

        times = (navigator.get_clock().now().nanoseconds, time.time_ns())
        payload = nav_event(
            event, self.config, self.session.name, goal_id, waypoint, times, **extra
        )
        self.events.publish(String(data=json.dumps(payload, sort_keys=True)))
        _log(f"{event} goal {goal_id} to waypoint {waypoint} {extra.get('result', '')}".rstrip())

    def housekeeping(self, stop: threading.Event) -> None:
        """Every few seconds: pad closed segments' names and enforce the recording cap."""
        while not stop.wait(HOUSEKEEPING_S):
            try:
                pad_segments(self.session, closed=False)
                for path in prune(self.config.record_dir, self.config.max_bytes, self.session):
                    _log(f"deleted {path.name} (over the recording cap)")
            except OSError as error:
                _log(f"housekeeping failed: {type(error).__name__}: {error}")

    def check(self) -> None:
        """Raise when a process this robot needs has stopped."""
        for name, process in (
            ("stack", self.trial.stack),
            ("recorder", self.recorder),
            ("rosbridge", self.bridge),
        ):
            if process is None or process.poll() is not None:
                raise RuntimeError(f"the {name} stopped")

    def patrol(self, navigator: object) -> None:
        """Drive between waypoints until a process stops."""
        import rclpy
        from geometry_msgs.msg import PoseStamped
        from nav2_simple_commander.robot_navigator import TaskResult

        clock = navigator.get_clock()
        results = {TaskResult.SUCCEEDED: "succeeded", TaskResult.CANCELED: "canceled"}
        while True:
            self.check()
            goal = next_waypoint(self.rng, self.at)
            target = PoseStamped()
            target.header.frame_id = "map"
            target.header.stamp = clock.now().to_msg()
            target.pose = self.run_sample._pose(*WAYPOINTS[goal])
            started = clock.now().nanoseconds
            accepted = navigator.goToPose(target)
            handle = getattr(navigator, "goal_handle", None)
            goal_id = (
                bytes(handle.goal_id.uuid).hex()
                if handle is not None and getattr(handle, "goal_id", None) is not None
                else uuid.uuid4().hex
            )
            if not accepted:
                self.emit(navigator, "terminal", goal_id, goal, result="rejected",
                          sim_started_ns=started)  # fmt: skip
                self.run_sample._wait_sim(navigator, 5.0)
                continue
            self.emit(navigator, "accepted", goal_id, goal)
            deadline = started / 1e9 + GOAL_LIMIT_SIM_S
            watchdog = Watchdog(started, time.monotonic())
            while not navigator.isTaskComplete():
                rclpy.spin_once(navigator, timeout_sec=0.05)
                self.check()
                now = clock.now().nanoseconds
                if watchdog.stalled(now, time.monotonic()):
                    raise RuntimeError(f"sim time stalled for {STALL_WALL_S:g} s during a goal")
                if now / 1e9 > deadline:
                    navigator.cancelTask()
            result = results.get(navigator.getResult(), "aborted")
            self.emit(navigator, "terminal", goal_id, goal, result=result, sim_started_ns=started)
            if result == "succeeded":
                self.at = goal
            else:
                navigator.clearAllCostmaps()

    def close(self) -> None:
        """Stop the recorder first (it closes the open segment), then the rest."""
        self.run_sample._stop(self.recorder, 30)
        if self.recorder is not None and self.session is not None:
            pad_segments(self.session, closed=True)
        self.run_sample._stop(self.bridge, 10)
        self.trial.close()


def run(config: SimpleNamespace) -> None:
    """Bring the robot up and patrol until a process stops or SIGTERM arrives."""
    import rclpy
    from nav2_simple_commander.robot_navigator import BasicNavigator
    from rclpy.parameter import Parameter

    os.makedirs(WORK, exist_ok=True)
    robot = LiveRobot(config)
    stop = threading.Event()
    rclpy.init()
    navigator = BasicNavigator(node_name="bagel_fleet_sim")
    navigator.set_parameters([Parameter("use_sim_time", Parameter.Type.BOOL, True)])
    try:
        _log(f"{config.robot}: starting at waypoint {robot.at} (seed {config.seed})")
        robot.trial.launch()
        robot.trial.ready(navigator)
        robot.publishers(navigator)
        robot.record(navigator)
        threading.Thread(target=robot.housekeeping, args=(stop,), daemon=True).start()
        robot.announce(navigator)
        robot.serve()
        pathlib.Path(READY).touch()
        robot.patrol(navigator)
    finally:
        stop.set()
        pathlib.Path(READY).unlink(missing_ok=True)
        robot.close()
        navigator.destroy_node()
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
        sys.path.insert(0, HOME)
        import run_sample

        sys.stdout.write(run_sample._tail(os.path.join(WORK, "stack.log")) + "\n")
        sys.stdout.write(f"error: {type(error).__name__}: {error}\n")
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
