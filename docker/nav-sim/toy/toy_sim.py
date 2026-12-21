"""A seeded toy robot that drives a route and writes a ROS 2 MCAP of what it did.

This is a stand-in for a real navigation stack, used to test the tuning loop. It is not a
model of any real robot and no number measured on it says anything about one.

A unicycle follows each leg of the route with a pure-pursuit controller that works from
what the robot *believes*: odometry that drifts, corrected by a simple localizer that now
and then pulls the belief towards a noisy measurement of the truth. A command reaches the
wheels a few ticks late. So the three knobs pull against each other:

* ``lookahead``: a short one reacts to the delay with wobble, a long one cuts the path;
* ``max_vel_x``: speed is time saved, and the delay's cost;
* ``correction_gain``: a low gain lets the drift build up, a high one passes the
  measurement noise on as jumps.

Everything is derived from the seed, so two runs of the same inputs write the same
recording. Time is the recording's own (simulated) clock.

Standard library, PyYAML, ``mcap`` and ``mcap-ros2-support``.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import random
import sys

import yaml
from mcap.records import Schema
from mcap_ros2.writer import Writer

START_S = 10.0  # the recording's clock at the first tick
DT = 0.05
DELAY_TICKS = 8  # a command reaches the wheels this many ticks late
ACCELERATE = 0.8  # m/s^2
DECELERATE = 1.5
MIN_LEG_M = 1e-6  # shorter than this is no leg
STRAIGHT = 1e-9  # curvature below this needs no slowing
ARRIVE_SHARE = 0.5  # the controller calls it arrived well inside the tolerance
SETTLE_S = 0.5  # standing still between arriving and the goal's terminal status
TAIL_S = 1.0
PLAN_POINTS = 41
MEASURE_NOISE_M = 0.08  # the localizer's measurement of the truth
MEASURE_NOISE_RAD = 0.02
CANCELED, SUCCEEDED, EXECUTING = 5, 4, 2
VERSION = 1

_TIME = "int32 sec\nuint32 nanosec"
_HEADER = "builtin_interfaces/Time stamp\nstring frame_id"
_VECTOR = "float64 x\nfloat64 y\nfloat64 z"
_QUAT = "float64 x\nfloat64 y\nfloat64 z\nfloat64 w"
_DEPS = {
    "builtin_interfaces/Time": _TIME,
    "std_msgs/Header": _HEADER,
    "geometry_msgs/Vector3": _VECTOR,
    "geometry_msgs/Point": _VECTOR,
    "geometry_msgs/Quaternion": _QUAT,
    "geometry_msgs/Pose": "geometry_msgs/Point position\ngeometry_msgs/Quaternion orientation",
    "geometry_msgs/Twist": "geometry_msgs/Vector3 linear\ngeometry_msgs/Vector3 angular",
    "geometry_msgs/Transform": (
        "geometry_msgs/Vector3 translation\ngeometry_msgs/Quaternion rotation"
    ),
    "geometry_msgs/PoseStamped": "std_msgs/Header header\ngeometry_msgs/Pose pose",
    "geometry_msgs/PoseWithCovariance": "geometry_msgs/Pose pose\nfloat64[36] covariance",
    "geometry_msgs/TwistWithCovariance": "geometry_msgs/Twist twist\nfloat64[36] covariance",
    "geometry_msgs/TransformStamped": (
        "std_msgs/Header header\nstring child_frame_id\ngeometry_msgs/Transform transform"
    ),
    "unique_identifier_msgs/UUID": "uint8[16] uuid",
    "action_msgs/GoalInfo": "unique_identifier_msgs/UUID goal_id\nbuiltin_interfaces/Time stamp",
    "action_msgs/GoalStatus": "action_msgs/GoalInfo goal_info\nint8 status",
    "nav2_msgs/NavigateToPose_Feedback": "int16 number_of_recoveries",
}
_TYPES = {
    "tf": ("tf2_msgs/msg/TFMessage", "geometry_msgs/TransformStamped[] transforms"),
    "odom": (
        "nav_msgs/msg/Odometry",
        "std_msgs/Header header\nstring child_frame_id\n"
        "geometry_msgs/PoseWithCovariance pose\ngeometry_msgs/TwistWithCovariance twist",
    ),
    "path": ("nav_msgs/msg/Path", "std_msgs/Header header\ngeometry_msgs/PoseStamped[] poses"),
    "twist": ("geometry_msgs/msg/Twist", _DEPS["geometry_msgs/Twist"]),
    "status": ("action_msgs/msg/GoalStatusArray", "action_msgs/GoalStatus[] status_list"),
    "feedback": (
        "nav2_msgs/action/NavigateToPose_FeedbackMessage",
        "unique_identifier_msgs/UUID goal_id\nnav2_msgs/NavigateToPose_Feedback feedback",
    ),
}

Pose = tuple[float, float, float]


class RouteError(ValueError):
    """The route or a parameter cannot be driven."""


# -- geometry ----------------------------------------------------------------------------


def wrap(angle: float) -> float:
    """Return ``angle`` in [-pi, pi)."""
    return (angle + math.pi) % (2 * math.pi) - math.pi


def compose(base: Pose, local: Pose) -> Pose:
    """Return ``local`` (stated in ``base``'s frame) in the frame ``base`` is stated in."""
    c, s = math.cos(base[2]), math.sin(base[2])
    return (
        base[0] + c * local[0] - s * local[1],
        base[1] + s * local[0] + c * local[1],
        wrap(base[2] + local[2]),
    )


def parse_route(text: str) -> list[Pose]:
    """Read ``"x,y,yaw;x,y,yaw;..."``: the start, then the goals."""
    try:
        poses = [tuple(float(v) for v in part.split(",")) for part in text.split(";")]
    except ValueError:
        raise RouteError(f"cannot read the route {text!r}") from None
    if len(poses) < 2 or any(len(p) != 3 for p in poses):  # noqa: PLR2004 -- x, y, yaw
        raise RouteError("a route is a start and at least one goal, each x,y,yaw")
    return poses


# -- messages ----------------------------------------------------------------------------


def _msgdef(body: str) -> str:
    seen: list[str] = []
    pending = [body]
    while pending:
        for line in pending.pop().splitlines():
            name = line.split()[0].removesuffix("[]")
            if name in _DEPS and name not in seen:
                seen.append(name)
                pending.append(_DEPS[name])
    return body + "".join(f"\n{'=' * 80}\nMSG: {name}\n{_DEPS[name]}" for name in seen)


def _stamp(seconds: float) -> dict[str, int]:
    nanos = round(seconds * 1e9)
    return {"sec": nanos // 1_000_000_000, "nanosec": nanos % 1_000_000_000}


def _header(seconds: float, frame: str) -> dict:
    return {"stamp": _stamp(seconds), "frame_id": frame}


def _vector(x: float = 0.0, y: float = 0.0, z: float = 0.0) -> dict[str, float]:
    return {"x": round(x, 9), "y": round(y, 9), "z": round(z, 9)}


def _quat(yaw: float) -> dict[str, float]:
    return {"x": 0.0, "y": 0.0, "z": round(math.sin(yaw / 2), 9), "w": round(math.cos(yaw / 2), 9)}


def _pose(pose: Pose) -> dict:
    return {"position": _vector(pose[0], pose[1]), "orientation": _quat(pose[2])}


def _twist(v: float, w: float) -> dict:
    return {"linear": _vector(v), "angular": _vector(z=w)}


def _transform(seconds: float, frames: tuple[str, str], pose: Pose) -> dict:
    return {
        "header": _header(seconds, frames[0]),
        "child_frame_id": frames[1],
        "transform": {"translation": _vector(pose[0], pose[1]), "rotation": _quat(pose[2])},
    }


def _odometry(seconds: float, frame: str, pose: Pose, v: float, w: float) -> dict:
    zeros = [0.0] * 36
    return {
        "header": _header(seconds, frame),
        "child_frame_id": "base_footprint",
        "pose": {"pose": _pose(pose), "covariance": zeros},
        "twist": {"twist": _twist(v, w), "covariance": zeros},
    }


class Recorder:
    """Write messages to an MCAP the way ``ros2 bag record`` would name and type them."""

    def __init__(self, stream: object) -> None:
        """Start a recording on ``stream``."""
        self.writer = Writer(stream)
        self.schemas: dict[str, Schema] = {}

    def _schema(self, kind: str) -> Schema:
        if kind in self.schemas:
            return self.schemas[kind]
        name, body = _TYPES[kind]
        text = _msgdef(body)
        if "_Feedback" not in name:
            schema = self.writer.register_msgdef(name, text)
        else:
            # The serializer's parser rejects the action type's underscore: the file gets the
            # real schema and the serializer a renamed copy of it.
            schema_id = self.writer._writer.register_schema(name, "ros2msg", text.encode())
            schema = Schema(
                id=schema_id,
                name=name.replace("_Feedback", "Feedback"),
                encoding="ros2msg",
                data=text.replace("_Feedback", "Feedback").encode(),
            )
        self.schemas[kind] = schema
        return schema

    def write(self, t: float, topic: str, kind: str, message: dict) -> None:
        """Write one message at simulated time ``t``."""
        nanos = round((START_S + t) * 1e9)
        self.writer.write_message(
            topic, self._schema(kind), message, log_time=nanos, publish_time=nanos
        )

    def finish(self) -> None:
        """Write the footer."""
        self.writer.finish()


# -- the robot ---------------------------------------------------------------------------


class Robot:
    """The truth, the odometry and the belief, one tick at a time."""

    def __init__(self, params: dict, start: Pose, seed: int, drift: float, out: Recorder) -> None:
        """Place the robot at ``start``, which it knows."""
        self.out = out
        self.rng = random.Random(seed)  # noqa: S311 -- a reproducible simulation, not a secret
        self.gain = float(params["localizer"]["correction_gain"])
        self.period = float(params["localizer"]["period_s"])
        self.drift = drift
        self.truth: Pose = start
        self.odom: Pose = (0.0, 0.0, 0.0)
        self.map_odom: Pose = start
        self.velocity = 0.0
        self.pending: list[tuple[float, float]] = [(0.0, 0.0)] * DELAY_TICKS
        self.t = 0.0
        self.ticks = 0
        self.last_correction = 0.0
        self.goal_id: list[int] | None = None
        self.driving = False  # the goal's plan and feedback are published only while it runs
        self.plan: list[Pose] = []

    @property
    def believed(self) -> Pose:
        """Where the robot thinks it is, in the map."""
        return compose(self.map_odom, self.odom)

    def _move(self, v: float, w: float) -> None:
        x, y, yaw = self.truth
        travelled = v * DT
        self.truth = (
            x + travelled * math.cos(yaw + w * DT / 2),
            y + travelled * math.sin(yaw + w * DT / 2),
            wrap(yaw + w * DT),
        )
        # Odometry reads a little long and turns a little too far per metre driven.
        step = travelled * (1.0 + self.drift / 2) + self.rng.gauss(0.0, 0.0005)
        turn = w * DT + self.drift * travelled + self.rng.gauss(0.0, 0.0005)
        ox, oy, oyaw = self.odom
        self.odom = (
            ox + step * math.cos(oyaw + turn / 2),
            oy + step * math.sin(oyaw + turn / 2),
            wrap(oyaw + turn),
        )

    def _correct(self) -> None:
        """Pull the belief a fraction of the way to a noisy measurement of the truth."""
        if self.gain <= 0.0 or self.t - self.last_correction < self.period - 1e-9:
            return
        self.last_correction = self.t
        mx = self.truth[0] + self.rng.gauss(0.0, MEASURE_NOISE_M)
        my = self.truth[1] + self.rng.gauss(0.0, MEASURE_NOISE_M)
        myaw = self.truth[2] + self.rng.gauss(0.0, MEASURE_NOISE_RAD)
        bx, by, byaw = self.believed
        target: Pose = (
            bx + self.gain * (mx - bx),
            by + self.gain * (my - by),
            wrap(byaw + self.gain * wrap(myaw - byaw)),
        )
        yaw = wrap(target[2] - self.odom[2])
        c, s = math.cos(yaw), math.sin(yaw)
        self.map_odom = (
            target[0] - (c * self.odom[0] - s * self.odom[1]),
            target[1] - (s * self.odom[0] + c * self.odom[1]),
            yaw,
        )

    def step(self, v_want: float, w_want: float) -> None:
        """Advance one tick towards the wanted speeds and write everything recorded."""
        if v_want > self.velocity:
            self.velocity = min(v_want, self.velocity + ACCELERATE * DT)
        else:
            self.velocity = max(v_want, self.velocity - DECELERATE * DT)
        self.pending.append((self.velocity, w_want))
        v, w = self.pending.pop(0)
        self._move(v, w)
        self.t += DT
        self.ticks += 1
        self._correct()
        self._record(self.velocity, w_want, v, w)

    def _record(self, v_cmd: float, w_cmd: float, v: float, w: float) -> None:
        t, now = self.t, START_S + self.t
        write = self.out.write
        write(t, "/odom", "odom", _odometry(now, "odom", self.odom, v, w))
        write(
            t,
            "/tf",
            "tf",
            {"transforms": [_transform(now, ("odom", "base_footprint"), self.odom)]},
        )
        write(t, "/tf", "tf", {"transforms": [_transform(now, ("map", "odom"), self.map_odom)]})
        write(t, "/ground_truth/odom", "odom", _odometry(now, "map", self.truth, v, w))
        write(t, "/cmd_vel", "twist", _twist(v_cmd, w_cmd))
        if self.driving and self.ticks % 20 == 0:
            self.publish_plan()
            feedback = {"goal_id": {"uuid": self.goal_id}, "feedback": {"number_of_recoveries": 0}}
            write(t, "/navigate_to_pose/_action/feedback", "feedback", feedback)

    def publish_plan(self) -> None:
        """Write the plan for the goal being driven."""
        now = START_S + self.t
        poses = [{"header": _header(now, "map"), "pose": _pose(p)} for p in self.plan]
        self.out.write(
            self.t,
            "/plan",
            "path",
            {"header": _header(now, "map"), "poses": poses},
        )

    def status(self, code: int) -> None:
        """Write the action status of the goal being driven."""
        info = {"goal_id": {"uuid": self.goal_id}, "stamp": _stamp(START_S)}
        message = {"status_list": [{"goal_info": info, "status": code}]}
        self.out.write(self.t, "/navigate_to_pose/_action/status", "status", message)


# -- the controller ----------------------------------------------------------------------


def _leg_plan(start: Pose, goal: Pose) -> list[Pose]:
    yaw = math.atan2(goal[1] - start[1], goal[0] - start[0])
    return [
        (
            start[0] + (goal[0] - start[0]) * i / (PLAN_POINTS - 1),
            start[1] + (goal[1] - start[1]) * i / (PLAN_POINTS - 1),
            yaw,
        )
        for i in range(PLAN_POINTS)
    ]


def _pursue(
    believed: Pose, start: Pose, goal: Pose, settings: dict, speed: float
) -> tuple[float, float]:
    """Return the (v, w) a pure-pursuit controller wants on this leg."""
    max_v = float(settings["max_vel_x"])
    max_w = float(settings["max_vel_theta"])
    lookahead = float(settings["lookahead"])
    ux, uy = goal[0] - start[0], goal[1] - start[1]
    length = math.hypot(ux, uy)
    ux, uy = ux / length, uy / length
    along = (believed[0] - start[0]) * ux + (believed[1] - start[1]) * uy
    reach = min(max(along, 0.0) + lookahead, length)
    tx, ty = start[0] + ux * reach, start[1] + uy * reach
    dx, dy = tx - believed[0], ty - believed[1]
    distance = max(math.hypot(dx, dy), 1e-6)
    alpha = wrap(math.atan2(dy, dx) - believed[2])
    if abs(alpha) > math.pi / 2:
        return 0.0, math.copysign(max_w / 2, alpha)  # turn on the spot first
    curvature = 2.0 * math.sin(alpha) / distance
    remaining = math.hypot(goal[0] - believed[0], goal[1] - believed[1])
    wanted = min(max_v, math.sqrt(2.0 * DECELERATE * 0.5 * remaining) + 0.05)
    if abs(curvature) > STRAIGHT:
        wanted = min(wanted, 0.6 * max_w / abs(curvature))
    wanted = max(wanted, 0.05)
    return wanted, max(-max_w, min(max_w, wanted * curvature))


# -- one run -----------------------------------------------------------------------------


def simulate(  # noqa: PLR0913 -- the inputs of one run
    params: dict,
    route: list[Pose],
    seed: int,
    time_limit: float,
    goal_tolerance: float,
    out: Recorder,
    drift: float = 0.04,
) -> dict:
    """Drive ``route`` and record it. Return what happened, in the recording's clock."""
    robot = Robot(params, route[0], seed, drift, out)
    settings = params["controller"]
    reached = 0
    for index, goal in enumerate(route[1:]):
        leg_start = route[index]
        robot.goal_id = [index + 1] * 16
        robot.plan = _leg_plan(leg_start, goal)
        robot.publish_plan()  # the plan first: a goal's plan is the latest when it starts
        robot.status(EXECUTING)
        robot.driving = True
        arrived = False
        while robot.t < time_limit:
            believed = robot.believed
            if (
                math.hypot(goal[0] - believed[0], goal[1] - believed[1])
                <= ARRIVE_SHARE * goal_tolerance
            ):
                arrived = True
                break
            robot.step(*_pursue(believed, leg_start, goal, settings, robot.velocity))
        robot.driving = False
        for _ in range(round(SETTLE_S / DT)):
            robot.step(0.0, 0.0)
        robot.status(SUCCEEDED if arrived else CANCELED)
        if not arrived:
            break
        reached += 1
    for _ in range(round(TAIL_S / DT)):
        robot.step(0.0, 0.0)
    return {"sim_seconds": round(robot.t, 3), "goals": len(route) - 1, "goals_reached": reached}


def record(  # noqa: PLR0913 -- the inputs of one run
    params_file: str,
    route: str,
    seed: int,
    time_limit: float,
    goal_tolerance: float,
    out_file: str,
    drift: float | None = None,
) -> dict:
    """Run from a params file and write ``out_file``; return the run's summary."""
    with open(params_file, encoding="utf-8") as stream:
        params = yaml.safe_load(stream)
    poses = parse_route(route)
    if time_limit <= 0 or goal_tolerance <= 0:
        raise RouteError("time_limit and goal_tolerance must be positive")
    for before, after in itertools.pairwise(poses):
        if math.hypot(after[0] - before[0], after[1] - before[1]) < MIN_LEG_M:
            raise RouteError("each goal must differ from the pose before it")
    with open(out_file, "wb") as stream:
        recorder = Recorder(stream)
        summary = simulate(
            params,
            poses,
            seed,
            time_limit,
            goal_tolerance,
            recorder,
            params["robot"]["odom_drift"] if drift is None else drift,
        )
        recorder.finish()
    return summary


def main(argv: list[str] | None = None) -> int:
    """Run from the command line; print the summary as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--params", required=True)
    parser.add_argument("--world", default="", help="named in the run, not used by the toy")
    parser.add_argument("--route", required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--time-limit", type=float, required=True)
    parser.add_argument("--goal-tolerance", type=float, required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--odom-drift", type=float)
    args = parser.parse_args(argv)
    try:
        summary = record(
            args.params,
            args.route,
            args.seed,
            args.time_limit,
            args.goal_tolerance,
            args.out,
            args.odom_drift,
        )
    except (RouteError, OSError, KeyError, ValueError, yaml.YAMLError) as error:
        sys.stderr.write(f"toy_sim: {type(error).__name__}: {error}\n")
        return 1
    sys.stdout.write(json.dumps(summary) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
