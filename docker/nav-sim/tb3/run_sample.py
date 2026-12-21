"""Run one TurtleBot3 trial: bring the stack up, record, drive the route, stop.

The shim starts this as

    run_sample.py --params FILE --world W --route R --seed S --time-limit T
                  --goal-tolerance G --out RECORDING

and reads the last JSON line it prints. In order:

1. launch Gazebo (headless), the robot, the bridge and Nav2 (``sample.launch.py``) with the
   patched params, the robot spawned at the route's first pose;
2. give AMCL that pose (``set_initial_pose`` in a second params file, so nothing races to
   publish ``/initialpose``) and wait until Nav2 is active **and AMCL has published
   map -> odom**, so the recording never starts before the robot has a believed pose in
   the map;
3. start ``ros2 bag record --use-sim-time``: message times are then sim time, the same
   clock as the header stamps, however slowly the simulator runs;
4. send each goal through NavigateToPose; cancel a goal still running when the scenario's
   ``time_limit`` (sim seconds, counted from the first goal) runs out;
5. stop the recorder, move the MCAP to ``--out``, stop the stack.

It exits 0 when a recording was made, whatever the goals' outcome (a goal not reached is a
score, not a crash), and 1 when the stack did not come up or nothing was recorded. The
stack's own output goes to a log file whose tail is printed on failure.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time

HOME = os.environ.get("BAGEL_NAV_HOME", "/opt/bagel-nav")
WORK = os.environ.get("BAGEL_NAV_WORK", "/tmp/nav")  # noqa: S108 -- the sandbox's /tmp
WORLDS = ("tb3_sandbox",)
STARTUP_WALL_S = float(os.environ.get("BAGEL_NAV_STACK_STARTUP_S", "240"))
RECORDER_WALL_S = 60.0
SETTLE_SIM_S = 1.0
TOPICS = (
    "/tf", "/tf_static", "/clock", "/odom", "/scan", "/cmd_vel", "/cmd_vel_nav",
    "/cmd_vel_smoothed", "/plan", "/amcl_pose", "/collision_monitor_state",
    "/behavior_tree_log", "/rosout", "/ground_truth/odom", "/map", "/goal_pose",
    "/navigate_to_pose/_action/status", "/navigate_to_pose/_action/feedback",
)  # fmt: skip


def parse_route(text: str) -> list[tuple[float, float, float]]:
    """``"x,y,yaw;x,y,yaw;..."``: the start pose, then one goal per pose."""
    poses = []
    for part in text.split(";"):
        values = [float(v) for v in part.split(",")]
        if len(values) != 3 or not all(math.isfinite(v) for v in values):  # noqa: PLR2004
            raise ValueError(f"a route pose is x,y,yaw; got {part!r}")
        poses.append(tuple(values))
    if len(poses) < 2:  # noqa: PLR2004
        raise ValueError("a route needs a start pose and at least one goal")
    return poses


def _tail(path: str, size: int = 1500) -> str:
    try:
        with open(path, "rb") as stream:
            stream.seek(max(os.path.getsize(path) - size, 0))
            return stream.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _stop(process: subprocess.Popen | None, grace: float) -> None:
    """SIGINT the process group, then SIGKILL what is left after ``grace`` seconds."""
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


class Trial:
    """One trial's processes and ROS node."""

    def __init__(self, args: argparse.Namespace) -> None:
        """Keep the arguments; nothing starts yet."""
        self.args = args
        self.route = parse_route(args.route)
        self.stack: subprocess.Popen | None = None
        self.recorder: subprocess.Popen | None = None
        self.stack_log = os.path.join(WORK, "stack.log")
        self.recorder_log = os.path.join(WORK, "recorder.log")
        self.bag = os.path.join(WORK, "bag")
        self.scans = 0

    def launch(self) -> None:
        """Start the simulator and Nav2."""
        x, y, yaw = self.route[0]
        initial = os.path.join(WORK, "initial_pose.yaml")
        with open(initial, "w", encoding="utf-8") as stream:
            pose = {"x": x, "y": y, "z": 0.0, "yaw": yaw}
            amcl = {"set_initial_pose": True, "initial_pose": pose}
            json.dump({"amcl": {"ros__parameters": amcl}}, stream)  # JSON is YAML
        command = [
            "ros2", "launch", os.path.join(HOME, "launch", "sample.launch.py"),
            f"params_file:={self.args.params}", f"initial_pose_file:={initial}",
            f"world:={self.args.world}",
            f"x:={x}", f"y:={y}", f"yaw:={yaw}", f"seed:={self.args.seed}",
        ]  # fmt: skip
        with open(self.stack_log, "wb") as log:
            self.stack = subprocess.Popen(  # noqa: S603 -- fixed command
                command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
            )

    def ready(self, navigator: object) -> None:
        """Wait for Nav2 and for AMCL's map -> odom."""
        import rclpy
        from tf2_ros import Buffer, TransformListener

        deadline = time.monotonic() + STARTUP_WALL_S
        buffer = Buffer()
        self._listener = TransformListener(buffer, navigator)
        while navigator.get_clock().now().nanoseconds == 0:  # no /clock yet
            self._alive(deadline, "the simulator published no clock")
            rclpy.spin_once(navigator, timeout_sec=0.2)
        # "map_server", not "amcl": the commander would otherwise publish its own initial
        # pose over the one AMCL already has.
        navigator.waitUntilNav2Active(navigator="bt_navigator", localizer="map_server")
        while not buffer.can_transform("map", "odom", rclpy.time.Time()):
            self._alive(deadline, "AMCL published no map -> odom")
            rclpy.spin_once(navigator, timeout_sec=0.2)

    def _alive(self, deadline: float, what: str) -> None:
        if self.stack is not None and self.stack.poll() is not None:
            raise RuntimeError(f"the stack exited {self.stack.returncode}")
        if time.monotonic() > deadline:
            raise RuntimeError(f"{what} within {STARTUP_WALL_S:g} s")

    def record(self) -> None:
        """Start the recorder and wait until it has subscribed."""
        command = [
            "ros2", "bag", "record", "--use-sim-time", "-s", "mcap",
            "--include-hidden-topics", "-o", self.bag,
            "--qos-profile-overrides-path", os.path.join(HOME, "recorder_qos.yaml"),
            "--topics", *TOPICS,
        ]  # fmt: skip
        with open(self.recorder_log, "wb") as log:
            self.recorder = subprocess.Popen(  # noqa: S603 -- fixed command
                command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
            )
        deadline = time.monotonic() + RECORDER_WALL_S
        while True:
            text = _tail(self.recorder_log, 1 << 16)
            if all(f"Subscribed to topic '{t}'" in text for t in ("/clock", "/tf", "/scan")):
                return
            if self.recorder.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("the recorder did not start: " + _tail(self.recorder_log, 600))
            time.sleep(0.2)

    def drive(self, navigator: object) -> dict:
        """Send every goal; return what happened, in sim seconds."""
        import rclpy
        from geometry_msgs.msg import PoseStamped
        from nav2_simple_commander.robot_navigator import TaskResult

        clock = navigator.get_clock()
        _wait_sim(navigator, SETTLE_SIM_S)
        began = clock.now().nanoseconds / 1e9
        deadline = began + self.args.time_limit
        outcomes = []
        for goal in self.route[1:]:
            target = PoseStamped()
            target.header.frame_id = "map"
            target.header.stamp = clock.now().to_msg()
            target.pose = _pose(*goal)
            if not navigator.goToPose(target):
                outcomes.append("rejected")
                break
            while not navigator.isTaskComplete():
                rclpy.spin_once(navigator, timeout_sec=0.05)
                if clock.now().nanoseconds / 1e9 > deadline:
                    navigator.cancelTask()
            result = navigator.getResult()
            outcomes.append(
                {TaskResult.SUCCEEDED: "succeeded", TaskResult.CANCELED: "canceled"}.get(
                    result, "failed"
                )
            )
            if outcomes[-1] != "succeeded":
                break
        _wait_sim(navigator, SETTLE_SIM_S)
        return {"began": began, "ended": clock.now().nanoseconds / 1e9, "goals": outcomes}

    def finish(self) -> None:
        """Stop the recorder and move its MCAP to ``--out``."""
        _stop(self.recorder, 30)
        files = sorted(glob.glob(os.path.join(self.bag, "*.mcap")))
        if len(files) != 1:
            raise RuntimeError(f"the recorder left {len(files)} MCAP files")
        shutil.move(files[0], self.args.out)

    def close(self) -> None:
        """Stop everything."""
        _stop(self.recorder, 10)
        _stop(self.stack, 20)


def _pose(x: float, y: float, yaw: float) -> object:
    from geometry_msgs.msg import Pose

    pose = Pose()
    pose.position.x, pose.position.y = x, y
    pose.orientation.z, pose.orientation.w = math.sin(yaw / 2), math.cos(yaw / 2)
    return pose


def _wait_sim(node: object, seconds: float) -> None:
    import rclpy

    clock = node.get_clock()
    until = clock.now().nanoseconds + seconds * 1e9
    while clock.now().nanoseconds < until:
        rclpy.spin_once(node, timeout_sec=0.05)


def run(args: argparse.Namespace) -> dict:
    """Run the trial; return the summary line."""
    import rclpy
    from nav2_simple_commander.robot_navigator import BasicNavigator
    from rclpy.parameter import Parameter
    from rclpy.qos import qos_profile_sensor_data
    from sensor_msgs.msg import LaserScan

    if args.world not in WORLDS:
        raise ValueError(f"unknown world {args.world!r}; this image has {', '.join(WORLDS)}")
    os.makedirs(WORK, exist_ok=True)
    trial = Trial(args)
    rclpy.init()
    navigator = BasicNavigator(node_name="bagel_sample")
    navigator.set_parameters([Parameter("use_sim_time", Parameter.Type.BOOL, True)])
    try:
        trial.launch()
        trial.ready(navigator)
        trial.record()

        def count(_message: object) -> None:
            trial.scans += 1

        navigator.create_subscription(LaserScan, "/scan", count, qos_profile_sensor_data)
        wall = time.monotonic()
        driven = trial.drive(navigator)
        wall = time.monotonic() - wall
        trial.finish()
    finally:
        trial.close()
        navigator.destroy_node()
        rclpy.try_shutdown()
    sim = driven["ended"] - driven["began"]
    return {
        "sim_seconds": round(sim, 3),
        "wall_seconds": round(wall, 3),
        "goals": driven["goals"],
        "scans": trial.scans,
    }


def main(argv: list[str] | None = None) -> int:
    """Run from the shim's command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--params", required=True)
    parser.add_argument("--world", required=True)
    parser.add_argument("--route", required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--time-limit", type=float, required=True)
    parser.add_argument("--goal-tolerance", type=float, required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        summary = run(args)
    except Exception as error:
        sys.stdout.write(_tail(os.path.join(WORK, "stack.log")) + "\n")
        sys.stdout.write(f"error: {type(error).__name__}: {error}\n")
        return 1
    sys.stdout.write(json.dumps(summary) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
