"""Build the SYNTHETIC navigation recordings used by ``test/nav``.

Every value comes from a deterministic model of a robot driving a straight line, so
each recording carries exact ground truth (``TRUTH``). They are not recorded data and
no number measured on them is a claim about a real robot or navigation stack.

The robot drives along map +x at 0.25 m/s, 0.05 m to the left of a straight plan.
``map -> odom`` is a constant (1.0, 0.5) offset unless a run disturbs it. Time is a
simulated clock starting at 10 s; the goal starts executing 1 s in. Message layouts
follow ROS 2 Jazzy / Nav2; only the fields scoring reads are declared.

Regenerate with ``uv run python scripts/build_nav_fixtures.py``.
"""

from __future__ import annotations

import dataclasses
import math
import pathlib
import sys

from mcap.records import Schema
from mcap_ros2.writer import Writer as Ros2Writer

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test" / "nav" / "fixtures"

START_S = 10.0
WALL_CLOCK_S = 1.8e9  # a system-clock epoch, far from the sim clock the other stamps use
DT = 0.05
GOAL_AT = 1.0  # seconds after the start at which the goal begins executing
SPEED = 0.25
LANE = 0.05  # lateral offset from the plan
OFFSET = (1.0, 0.5)  # map -> odom
GOAL_X = 4.0
SETTLE = 1.0  # stationary time before SUCCEEDED
SCAN_MIN = 0.6
GOAL_ID = list(range(1, 17))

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
    "nav2_msgs/BehaviorTreeStatusChange": (
        "builtin_interfaces/Time timestamp\nstring node_name\nuint16 uid\n"
        "string previous_status\nstring current_status"
    ),
}

TYPES = {
    "tf": ("tf2_msgs/msg/TFMessage", "geometry_msgs/TransformStamped[] transforms"),
    "odom": (
        "nav_msgs/msg/Odometry",
        "std_msgs/Header header\nstring child_frame_id\n"
        "geometry_msgs/PoseWithCovariance pose\ngeometry_msgs/TwistWithCovariance twist",
    ),
    "path": (
        "nav_msgs/msg/Path",
        "std_msgs/Header header\ngeometry_msgs/PoseStamped[] poses",
    ),
    "pose_stamped": ("geometry_msgs/msg/PoseStamped", _DEPS["geometry_msgs/PoseStamped"]),
    "pose_cov": (
        "geometry_msgs/msg/PoseWithCovarianceStamped",
        "std_msgs/Header header\ngeometry_msgs/PoseWithCovariance pose",
    ),
    "twist": ("geometry_msgs/msg/Twist", _DEPS["geometry_msgs/Twist"]),
    "twist_stamped": (
        "geometry_msgs/msg/TwistStamped",
        "std_msgs/Header header\ngeometry_msgs/Twist twist",
    ),
    "status": ("action_msgs/msg/GoalStatusArray", "action_msgs/GoalStatus[] status_list"),
    "feedback": (
        "nav2_msgs/action/NavigateToPose_FeedbackMessage",
        "unique_identifier_msgs/UUID goal_id\nnav2_msgs/NavigateToPose_Feedback feedback",
    ),
    "bt_log": (
        "nav2_msgs/msg/BehaviorTreeLog",
        "builtin_interfaces/Time timestamp\nnav2_msgs/BehaviorTreeStatusChange[] event_log",
    ),
    "collision": (
        "nav2_msgs/msg/CollisionMonitorState",
        "uint8 action_type\nstring polygon_name",
    ),
    "rosout": (
        "rcl_interfaces/msg/Log",
        (
            "builtin_interfaces/Time stamp\nuint8 level\nstring name\nstring msg\n"
            "string file\nstring function\nuint32 line"
        ),
    ),
    "scan": (
        "sensor_msgs/msg/LaserScan",
        (
            "std_msgs/Header header\nfloat32 angle_min\nfloat32 angle_max\n"
            "float32 angle_increment\nfloat32 time_increment\nfloat32 scan_time\n"
            "float32 range_min\nfloat32 range_max\nfloat32[] ranges\nfloat32[] intensities"
        ),
    ),
}


def msgdef(body: str) -> str:
    """Append the definition of every nested type ``body`` uses."""
    seen: list[str] = []
    pending = [body]
    while pending:
        for line in pending.pop().splitlines():
            name = line.split()[0].removesuffix("[]")
            if name in _DEPS and name not in seen:
                seen.append(name)
                pending.append(_DEPS[name])
    return body + "".join(f"\n{'=' * 80}\nMSG: {name}\n{_DEPS[name]}" for name in seen)


@dataclasses.dataclass(frozen=True)
class Run:
    """One scripted run. Times are seconds from the start of the recording."""

    distance: float = GOAL_X  # metres driven according to odometry
    stops: tuple[tuple[float, float], ...] = ()  # (start, seconds): collision monitor STOP
    recovery: tuple[float, float, float] | None = None  # (freeze start, freeze s, spin s)
    jump: float = 0.0  # map -> odom x step halfway through
    drift_steps: int = 0  # map -> odom x steps of 0.025 m, one per second
    truth_offset: float = 0.0  # ground truth x minus believed x
    outcome: int = 4  # terminal action status
    stall: float = SETTLE  # stationary time between arriving and the terminal status
    stamped_cmd: bool = False
    namespace: str = ""
    only_odom: bool = False
    ends: tuple[tuple[str, float], ...] = ()  # (input, when it stops being recorded)
    odometry: bool = True  # False: neither /odom nor odom -> base is recorded
    empty: bool = False
    collision_state: bool = True
    rosout: bool = False
    rosout_wall_clock: bool = False  # /rosout stamped by the system clock, as ROS 2 does in sim
    feedback: bool = True
    bt_log: bool = False
    bt_wall_clock: bool = False  # transitions stamped by the system clock, as Nav2 does in sim
    spin_status: bool = False
    through_goal: bool = False  # a navigate_through_poses goal overlapping the other one
    old_spin: bool = False  # a spin that finished before the recording, still listed
    action_status: bool = True
    map_tf: bool = True
    amcl_pose: bool = False
    amcl_frame: str = "map"  # frame the localization pose is stated in
    truth: bool = True
    odom_child: str = "base_footprint"  # the frame the odometry poses describe
    odom_frame_id: str = "odom"  # frame the odometry poses are stated in
    truth_child: str = "base_footprint"  # the frame the ground truth describes
    truth_frame: str = "map"  # frame the ground truth is stated in
    plan_topic: str = "/plan"
    odom_plan: bool = False  # the plan, and so the goal, in odometry coordinates
    plan_once: bool = False  # publish only when the goal starts
    base_plan: bool = False  # a plan in the base frame, across the direction of travel
    frames: tuple[str, str] = ("map", "odom")  # names of the map and odometry frames
    tf_future_s: float = 0.0  # how far map -> odom is future-dated, as AMCL does
    map_tf_from: float = 0.0  # when the localizer first publishes map -> odom
    wall_log_offset_s: float = 0.0  # recorder log clock minus the header clock

    @property
    def halts(self) -> list[tuple[float, float, str]]:
        """Return the stationary intervals while the goal runs: (start, end, kind)."""
        halts = [(start, start + length, "stop") for start, length in self.stops]
        if self.recovery:
            start, freeze, spin = self.recovery
            halts += [
                (start, start + freeze, "freeze"),
                (start + freeze, start + freeze + spin, "spin"),
            ]
        return sorted(halts)

    def records(self, name: str, t: float) -> bool:
        """Whether input ``name`` is still being recorded at ``t``."""
        return t <= dict(self.ends).get(name, math.inf) + 1e-9

    @property
    def arrival(self) -> float:
        """Return when driving ends."""
        return GOAL_AT + self.distance / SPEED + sum(b - a for a, b, _ in self.halts)

    @property
    def finish(self) -> float:
        """Return when the goal reaches its terminal status."""
        return self.arrival + self.stall


RUNS: dict[str, Run] = {
    "run_01": Run(),
    "run_02": Run(distance=3.6, jump=0.4),
    "run_03": Run(distance=3.75, drift_steps=10),
    "run_04": Run(stops=((5.0, 3.0), (12.0, 4.0))),
    "run_05": Run(stops=((5.0, 3.0), (12.0, 4.0)), collision_state=False),
    "run_06": Run(recovery=(6.0, 3.0, 4.0)),
    "run_07": Run(distance=2.0, outcome=6, stall=6.0),
    "run_08": Run(truth_offset=-1.0),
    "run_09": Run(stamped_cmd=True),
    "run_10": Run(namespace="/robot1"),
    "run_11": Run(only_odom=True),
    "run_12": Run(empty=True),
}

# What each run's scores must be. ``None``: the score must be unavailable.
TRUTH: dict[str, dict[str, float | None]] = {
    "run_01": {
        "goal_reached": 1.0,
        "goals_reached_fraction": 1.0,
        "time_to_goal_s": 17.0,
        "path_dev_mean_m": LANE,
        "path_dev_p95_m": LANE,
        "path_dev_max_m": LANE,
        "path_length_ratio": 1.0,
        "freeze_count": 0,
        "freeze_seconds": 0.0,
        "collision_stop_count": 0,
        "collision_stop_seconds": 0.0,
        "recovery_count": 0,
        "loc_jump_count": 0,
        "loc_jump_max_m": 0.0,
        "loc_jump_max_deg": 0.0,
        "loc_correction_per_m": 0.0,
        "loc_error_rmse_m": 0.0,
        "loc_error_max_m": 0.0,
        "min_obstacle_distance_m": SCAN_MIN - 0.2,
    },
    "run_02": {
        "loc_jump_count": 1,
        "loc_jump_max_m": 0.4,
        "loc_correction_per_m": 0.4 / 3.6,
        "loc_error_max_m": 0.4,
        "goal_reached": 1.0,
        "time_to_goal_s": 15.4,
    },
    "run_03": {
        "loc_jump_count": 0,
        "loc_jump_max_m": 0.025,
        "loc_correction_per_m": 0.25 / 3.75,
        "loc_error_max_m": 0.25,
        "goal_reached": 1.0,
    },
    "run_04": {
        "collision_stop_count": 2,
        "collision_stop_seconds": 7.0,
        "freeze_count": 2,
        "freeze_seconds": 7.0,
        "time_to_goal_s": 24.0,
        "goal_reached": 1.0,
    },
    "run_06": {
        "recovery_count": 1,
        "freeze_count": 1,
        "freeze_seconds": 3.0,
        "collision_stop_count": 0,
        "goal_reached": 1.0,
    },
    "run_07": {
        "goal_reached": 0.0,
        "goals_reached_fraction": 0.0,
        "time_to_goal_s": None,
        "freeze_count": 1,
        "freeze_seconds": 6.0,
    },
    "run_08": {
        "goal_reached": 0.0,
        "time_to_goal_s": None,
        "loc_error_rmse_m": 1.0,
        "loc_jump_count": 0,
    },
}
TRUTH["run_05"] = TRUTH["run_04"]
TRUTH["run_09"] = TRUTH["run_01"]
TRUTH["run_10"] = TRUTH["run_01"]


def _stamp(seconds: float) -> dict[str, int]:
    nanos = round(seconds * 1e9)
    return {"sec": nanos // 1_000_000_000, "nanosec": nanos % 1_000_000_000}


def _header(seconds: float, frame: str) -> dict:
    return {"stamp": _stamp(seconds), "frame_id": frame}


def _vector(x: float = 0.0, y: float = 0.0, z: float = 0.0) -> dict[str, float]:
    return {"x": round(x, 9), "y": round(y, 9), "z": round(z, 9)}


def _quat(yaw: float) -> dict[str, float]:
    return {"x": 0.0, "y": 0.0, "z": round(math.sin(yaw / 2), 9), "w": round(math.cos(yaw / 2), 9)}


def _pose(x: float, y: float, yaw: float = 0.0) -> dict:
    return {"position": _vector(x, y), "orientation": _quat(yaw)}


def _twist(v: float, w: float = 0.0) -> dict:
    return {"linear": _vector(v), "angular": _vector(z=w)}


def _transform(
    seconds: float, frames: tuple[str, str], pose: tuple[float, float, float]
) -> dict[str, object]:
    x, y, yaw = pose
    return {
        "header": _header(seconds, frames[0]),
        "child_frame_id": frames[1],
        "transform": {"translation": _vector(x, y), "rotation": _quat(yaw)},
    }


def _odometry(
    seconds: float,
    frame: str,
    pose: tuple[float, float, float],
    twist: dict,
    child: str = "base_footprint",
) -> dict[str, object]:
    zeros = [0.0] * 36
    return {
        "header": _header(seconds, frame),
        "child_frame_id": child,
        "pose": {"pose": _pose(*pose), "covariance": zeros},
        "twist": {"twist": twist, "covariance": zeros},
    }


class _State:
    """The modelled robot at one instant."""

    def __init__(self, run: Run, t: float) -> None:
        halted = [(a, b, kind) for a, b, kind in run.halts if a - 1e-9 <= t < b - 1e-9]
        self.kind = halted[0][2] if halted else None
        driving = GOAL_AT - 1e-9 <= t < run.arrival - 1e-9
        self.v = SPEED if driving and not self.kind else 0.0
        self.w = math.pi / 2 if self.kind == "spin" else 0.0
        moved_for = min(max(t - GOAL_AT, 0.0), run.arrival - GOAL_AT)
        moved_for -= sum(min(max(t - a, 0.0), b - a) for a, b, _ in run.halts)
        self.odom_x = SPEED * moved_for
        spin = run.recovery[2] if run.recovery else 0.0
        spun = min(max(t - (run.recovery[0] + run.recovery[1]), 0.0), spin) if run.recovery else 0.0
        self.yaw = math.pi / 2 * spun  # a full turn for the 4 s spin
        self.offset_x = OFFSET[0]
        if run.jump and t >= GOAL_AT + run.distance / SPEED / 2 - 1e-9:
            self.offset_x += run.jump
        if run.drift_steps:
            self.offset_x += 0.025 * min(max(int(t - GOAL_AT + 1e-9), 0), run.drift_steps)


class _Writer:
    def __init__(self, stream: object, run: Run) -> None:
        self.run = run
        self.writer = Ros2Writer(stream)
        self.schemas: dict[str, object] = {}

    def _register(self, name: str, text: str) -> Schema:
        """Register a schema under the name rosbag2 would record it with.

        Action feedback types have an underscore, which the serializer's parser rejects,
        so the file gets the real schema and the serializer a renamed copy of it.
        """
        if "_Feedback" not in name:
            return self.writer.register_msgdef(name, text)
        schema_id = self.writer._writer.register_schema(name, "ros2msg", text.encode())
        renamed = text.replace("_Feedback", "Feedback").encode()
        return Schema(
            id=schema_id,
            name=name.replace("_Feedback", "Feedback"),
            encoding="ros2msg",
            data=renamed,
        )

    def _schema(self, kind: str) -> Schema:
        name, body = TYPES[kind]
        if kind not in self.schemas:
            self.schemas[kind] = self._register(name, msgdef(body))
        return self.schemas[kind]

    def declare(self, topic: str, kind: str) -> None:
        """Create a topic before (or without) any message, as a recorder does."""
        topic = self.run.namespace + topic
        channel = self.writer._writer.register_channel(topic, "cdr", self._schema(kind).id)
        self.writer._channel_ids[topic] = channel

    def __call__(self, t: float, topic: str, kind: str, message: dict) -> None:
        log_ns = round((START_S + t + self.run.wall_log_offset_s) * 1e9)
        self.writer.write_message(
            self.run.namespace + topic,
            self._schema(kind),
            message,
            log_time=log_ns,
            publish_time=log_ns,
        )


def _status(code: int, goal_id: list[int] = GOAL_ID, accepted: float = GOAL_AT) -> dict:
    info = {"goal_id": {"uuid": goal_id}, "stamp": _stamp(START_S + accepted)}
    return {"status_list": [{"goal_info": info, "status": code}]}


def _at(t: float, when: float) -> bool:
    return abs(t - when) < DT / 2


def _goal(run: Run, write: _Writer, t: float, tick: int) -> None:
    """Write the action status, and the plan and feedback at 1 Hz."""
    if run.action_status:
        if _at(t, GOAL_AT):
            write(t, "/navigate_to_pose/_action/status", "status", _status(2))
        if _at(t, run.finish):
            write(t, "/navigate_to_pose/_action/status", "status", _status(run.outcome))
    if run.through_goal:
        status = "/navigate_through_poses/_action/status"
        for when, code in ((GOAL_AT + 1.0, 2), (run.finish, run.outcome)):
            if _at(t, when):
                write(t, status, "status", _status(code, goal_id=[7] * 16, accepted=GOAL_AT + 1.0))
    if tick % 20 or not GOAL_AT - 1e-9 <= t < run.finish:
        return
    if not run.plan_once or _at(t, GOAL_AT):
        _plan(run, write, t)
    if run.feedback:
        recoveries = int(bool(run.recovery) and t >= run.recovery[0] + run.recovery[1])
        message = {"goal_id": {"uuid": GOAL_ID}, "feedback": {"number_of_recoveries": recoveries}}
        write(t, "/navigate_to_pose/_action/feedback", "feedback", message)


def _plan(run: Run, write: _Writer, t: float) -> None:
    now = START_S + t
    frame = "base_footprint" if run.base_plan else "odom" if run.odom_plan else "map"
    if run.base_plan:
        points = [(0.0, -1.0), (0.0, 1.0)]
    elif run.odom_plan:
        points = [(GOAL_X * i / 40, 0.0) for i in range(41)]
    else:
        points = [(OFFSET[0] + GOAL_X * i / 40, OFFSET[1]) for i in range(41)]
    poses = [{"header": _header(now, frame), "pose": _pose(x, y)} for x, y in points]
    write(t, run.plan_topic, "path", {"header": _header(now, frame), "poses": poses})


def _collisions(run: Run, write: _Writer, t: float) -> None:
    """Write the collision monitor's state changes and log lines."""
    for start, length in run.stops:
        for when, code, polygon, text in (
            (start, 1, "PolygonStop", "Robot to stop due to PolygonStop polygon"),
            (start + length, 0, "", "Robot to continue normal operation"),
        ):
            if not _at(t, when):
                continue
            if run.collision_state:
                state = {"action_type": code, "polygon_name": polygon}
                write(t, "/collision_monitor_state", "collision", state)
            if run.rosout:
                log = {"level": 20, "name": "collision_monitor", "msg": text}
                log |= {"file": "", "function": "", "line": 0}
                wall = WALL_CLOCK_S if run.rosout_wall_clock else 0.0
                write(t, "/rosout", "rosout", {"stamp": _stamp(wall + START_S + t), **log})


def _recovery(run: Run, write: _Writer, t: float) -> None:
    """Write the behaviour tree log and spin status around the recovery spin."""
    if run.old_spin and _at(t, 0.0):
        write(t, "/spin/_action/status", "status", _status(4, goal_id=[9] * 16, accepted=-9.0))
    if not run.recovery:
        return
    start = run.recovery[0] + run.recovery[1]
    changes = ((start, "IDLE", "RUNNING", 2), (start + run.recovery[2], "RUNNING", "SUCCESS", 4))
    for when, before, after, code in changes:
        if not _at(t, when):
            continue
        if run.bt_log:
            wall = WALL_CLOCK_S if run.bt_wall_clock else 0.0
            change = {
                "timestamp": _stamp(wall + START_S + t),
                "node_name": "Spin",
                "uid": 1,
                "previous_status": before,
                "current_status": after,
            }
            log = {"timestamp": _stamp(START_S + t), "event_log": [change]}
            write(t, "/behavior_tree_log", "bt_log", log)
        if run.spin_status:
            write(t, "/spin/_action/status", "status", _status(code))


def build(run: Run, path: pathlib.Path) -> pathlib.Path:
    """Write ``run`` to ``path`` deterministically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as stream:
        write = _Writer(stream, run)
        if run.collision_state and not (run.only_odom or run.empty):
            write.declare("/collision_monitor_state", "collision")
        ticks = 0 if run.empty else round((run.finish + 1.0) / DT) + 1
        for tick in range(ticks):
            _tick(run, write, tick)
        write.writer.finish()
    return path


def _tick(run: Run, write: _Writer, tick: int) -> None:
    t = tick * DT
    now = START_S + t
    state = _State(run, t)
    twist = _twist(state.v, state.w)
    in_odom = (state.odom_x, LANE, state.yaw)
    odometry = run.odometry and run.records("odom", t)
    if odometry:
        write(t, "/odom", "odom", _odometry(now, run.odom_frame_id, in_odom, twist, run.odom_child))
    if run.only_odom:
        return
    map_frame, odom_frame = run.frames
    transform = _transform(now, (odom_frame, "base_footprint"), in_odom)
    if odometry:
        write(t, "/tf", "tf", {"transforms": [transform]})
    if run.map_tf and t >= run.map_tf_from - 1e-9:
        offset = (state.offset_x, OFFSET[1], 0.0)
        correction = _transform(now + run.tf_future_s, run.frames, offset)
        write(t, "/tf", "tf", {"transforms": [correction]})
    if run.amcl_pose and tick % 2 == 0:
        believed = _pose(state.odom_x + state.offset_x, OFFSET[1] + LANE, state.yaw)
        pose = {"pose": believed, "covariance": [0.0] * 36}
        write(t, "/amcl_pose", "pose_cov", {"header": _header(now, run.amcl_frame), "pose": pose})
    if run.truth and run.records("truth", t):
        # A jump or drift step here is a correction: truth already includes all of them.
        corrected = OFFSET[0] + run.jump + 0.025 * run.drift_steps
        in_map = (state.odom_x + corrected + run.truth_offset, OFFSET[1] + LANE, state.yaw)
        write(
            t,
            "/ground_truth/odom",
            "odom",
            _odometry(now, run.truth_frame, in_map, twist, run.truth_child),
        )
    _commands(run, write, t, state)
    if tick % 4 == 0 and run.records("scan", t):
        scan = {
            "header": _header(now, "base_scan"),
            "range_min": 0.1,
            "range_max": 10.0,
            "ranges": [2.0, SCAN_MIN, float("inf"), 0.0, 3.0],
            "intensities": [],
            "angle_min": -1.0,
            "angle_max": 1.0,
            "angle_increment": 0.5,
            "time_increment": 0.0,
            "scan_time": 0.0,
        }
        write(t, "/scan", "scan", scan)
    _goal(run, write, t, tick)
    _collisions(run, write, t)
    _recovery(run, write, t)


def _commands(run: Run, write: _Writer, t: float, state: _State) -> None:
    """Write the controller, smoother and collision monitor velocity topics."""
    stopped_since = next(
        (a for a, b, kind in run.halts if kind == "stop" and a - 1e-9 <= t < b - 1e-9), None
    )
    wanted = SPEED if stopped_since is not None else state.v
    twist = _twist(wanted, state.w)
    if run.records("smoothed", t):
        write(t, "/cmd_vel_smoothed", "twist", twist)
    # Like Nav2's monitor: publish zero for 1 s after stopping, then go quiet.
    if stopped_since is not None and t - stopped_since > 1.0:
        return
    if not run.records("cmd", t):
        return
    out = _twist(state.v, state.w)
    if run.stamped_cmd:
        write(
            t,
            "/cmd_vel",
            "twist_stamped",
            {"header": _header(START_S + t, "base_footprint"), "twist": out},
        )
    else:
        write(t, "/cmd_vel", "twist", out)


def build_all(directory: pathlib.Path = FIXTURES) -> list[pathlib.Path]:
    """Write every committed fixture into ``directory``."""
    return [build(run, directory / f"{name}.mcap") for name, run in RUNS.items()]


if __name__ == "__main__":
    for built in build_all():
        sys.stdout.write(f"{built}\n")
