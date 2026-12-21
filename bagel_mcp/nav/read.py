"""Read what navigation scoring needs from a recording, within bounds.

MCAP files are read with the core ``mcap`` library; ROS 1 ``.bag`` and ROS 2 ``.db3``
bags go through :mod:`bagel_mcp.bags` (the ``ros`` extra). Each needed message is
reduced to a few numbers as it is read, and every time ends up on one clock: header
stamps where the message has one, the recorder's log time (shifted onto the header
clock) where it does not.

The recording may come from an untrusted run, so message count, decoded bytes, chunk
size and time span are all capped.
"""

import bz2
import contextlib
import dataclasses
import hashlib
import io
import math
import pathlib
import sqlite3
from collections.abc import Callable, Iterator
from typing import IO

import numpy as np
import zstandard
from mcap.reader import make_reader
from mcap.records import Channel, Chunk, Schema
from mcap.stream_reader import StreamReader

from bagel_mcp import bags
from bagel_mcp.message.mcap import decoder_for
from bagel_mcp.nav import frames
from bagel_mcp.source.mcap import McapBag

SIM_CLOCK_BELOW_S = 1e8  # header stamps under three years since zero are a simulated clock
CLOCKS_AGREE_WITHIN_S = 1.0
BT_BATCH_S = 60.0  # a behaviour tree log batch is not published longer than this after its events
POSE_SPACING_S = 0.019  # keep at most about 50 poses a second
MAX_CHUNK_BYTES = 256 * 1024 * 1024
MAX_PLAN_POINTS = 1000


class RecordingError(Exception):
    """The path is not a recording that can be read."""


class RecordingTooLargeError(RecordingError):
    """The recording exceeds a configured bound."""


@dataclasses.dataclass(frozen=True)
class Role:
    """One kind of input: its usual topic name and the message types it accepts."""

    topic: str
    types: tuple[str, ...]
    by_type: bool = False  # take the only topic of this type when the name is absent


_STATUS = ("action_msgs/GoalStatusArray",)
_PATH = ("nav_msgs/Path",)
_ODOMETRY = ("nav_msgs/Odometry",)
_TWIST = ("geometry_msgs/Twist", "geometry_msgs/TwistStamped")
_POSE_COV = ("geometry_msgs/PoseWithCovarianceStamped",)

ROLES: dict[str, Role] = {
    "tf": Role("/tf", ("tf2_msgs/TFMessage",), by_type=True),
    "odom": Role("/odom", _ODOMETRY, by_type=True),
    "truth": Role("/ground_truth/odom", _ODOMETRY),
    "cmd_vel": Role("/cmd_vel", _TWIST, by_type=True),
    "cmd_vel_smoothed": Role("/cmd_vel_smoothed", _TWIST),
    "nav_status": Role("/navigate_to_pose/_action/status", _STATUS),
    "nav_through_status": Role("/navigate_through_poses/_action/status", _STATUS),
    "nav_feedback": Role(
        "/navigate_to_pose/_action/feedback", ("nav2_msgs/NavigateToPose_FeedbackMessage",)
    ),
    "nav_through_feedback": Role(
        "/navigate_through_poses/_action/feedback",
        ("nav2_msgs/NavigateThroughPoses_FeedbackMessage",),
    ),
    "plan": Role("/plan", _PATH),
    "received_plan": Role("/received_global_plan", _PATH),
    "transformed_plan": Role("/transformed_global_plan", _PATH),
    "amcl_pose": Role("/amcl_pose", _POSE_COV),
    "rtabmap_pose": Role("/rtabmap/localization_pose", _POSE_COV),
    "goal_pose": Role("/goal_pose", ("geometry_msgs/PoseStamped",)),
    "collision_state": Role(
        "/collision_monitor_state", ("nav2_msgs/CollisionMonitorState",), by_type=True
    ),
    "rosout": Role("/rosout", ("rcl_interfaces/Log",), by_type=True),
    "scan": Role("/scan", ("sensor_msgs/LaserScan",), by_type=True),
    "bt_log": Role("/behavior_tree_log", ("nav2_msgs/BehaviorTreeLog",), by_type=True),
    "spin_status": Role("/spin/_action/status", _STATUS),
    "backup_status": Role("/backup/_action/status", _STATUS),
    "wait_status": Role("/wait/_action/status", _STATUS),
}
# Never taken by type: they share a type with a role but mean something else.
_OTHER_TOPICS = ("/tf_static", "/cmd_vel_nav")


@dataclasses.dataclass(frozen=True)
class ReadOptions:
    """What to read, and the bounds on reading it."""

    max_messages: int
    max_bytes: int
    max_duration_s: float
    topics: dict[str, str] = dataclasses.field(default_factory=dict)
    namespace: str = ""
    map_frame: str = "map"
    odom_frame: str = "odom"
    base_frame: str | None = None  # the robot's base frame, when the config names it


@dataclasses.dataclass
class Recording:
    """The compact series scoring works on. Times are seconds from the first message."""

    topics: dict[str, str]  # role -> the topic read for it
    wanted: dict[str, str]  # role -> the topic that would be read
    sha256: str
    duration_s: float
    clock: str
    series: dict[str, list[tuple]]  # key -> [(t, ...)], sorted by t
    edges: dict[str, list[tuple]]  # odom child frame -> [(t, pose)]
    unreadable: set[str]  # topics with at least one message that could not be decoded
    notes: list[str] = dataclasses.field(default_factory=list)  # advice for the report

    def get(self, key: str) -> list[tuple]:
        """Return a series, empty if nothing was read for it."""
        return self.series.get(key, [])


def _short_type(name: str) -> str:
    """``nav_msgs/msg/Odometry`` -> ``nav_msgs/Odometry``."""
    parts = name.split("/")
    return f"{parts[0]}/{parts[-1]}"


def resolve(
    available: dict[str, str], overrides: dict[str, str], namespace: str
) -> tuple[dict[str, str], dict[str, str]]:
    """Return (role -> topic found, role -> topic wanted).

    Exact name first; an overridden name is never replaced. Otherwise, for roles that
    allow it, the only topic of an accepted type.
    """
    prefix = namespace.rstrip("/")
    defaults = {prefix + role.topic for role in ROLES.values()}
    defaults |= {prefix + topic for topic in _OTHER_TOPICS}
    defaults |= set(overrides.values())  # a topic named for one role is not another's
    found: dict[str, str] = {}
    wanted: dict[str, str] = {}
    for name, role in ROLES.items():
        wanted[name] = overrides.get(name, prefix + role.topic)
        accepted = [t for t, kind in available.items() if _short_type(kind) in role.types]
        if wanted[name] in accepted:
            found[name] = wanted[name]
        elif role.by_type and name not in overrides:
            others = [
                t
                for t in accepted
                if t.startswith(prefix + "/") and t not in defaults and "/_action/" not in t
            ]
            if len(others) == 1:
                found[name] = others[0]
    return found, wanted


def namespace_hint(available: dict[str, str], namespace: str) -> str | None:
    """Suggest ``namespace=<ns>`` when the action status topics sit under a prefix not given."""
    if namespace:
        return None
    suffix = ROLES["nav_status"].topic
    spaces = sorted(
        {t[: -len(suffix)] for t in available if t.endswith(suffix) and len(t) > len(suffix)}
    )
    if not spaces or suffix in available:
        return None
    return (
        f"no {suffix} topic, but {spaces[0]}{suffix} exists: "
        f"set namespace={spaces[0]} if the robot runs under that namespace"
    )


# -- sources ------------------------------------------------------------------------


_SEPARATOR = "\n" + "=" * 80 + "\nMSG: "
_UUID = "unique_identifier_msgs/UUID\nuint8[16] uuid"
_GOAL_STATUS = (
    "GoalStatus[] status_list" + _SEPARATOR + "action_msgs/GoalStatus\nGoalInfo goal_info\n"
    "int8 status" + _SEPARATOR + "action_msgs/GoalInfo\nunique_identifier_msgs/UUID goal_id\n"
    "builtin_interfaces/Time stamp" + _SEPARATOR + _UUID
)
_NAV_FEEDBACK = (
    "geometry_msgs/PoseStamped current_pose\nbuiltin_interfaces/Duration navigation_time\n"
    "builtin_interfaces/Duration estimated_time_remaining\nint16 number_of_recoveries\n"
    "float32 distance_remaining"
)
_STAMPED_POSE = (
    _SEPARATOR
    + "geometry_msgs/PoseStamped\nstd_msgs/Header header\ngeometry_msgs/Pose pose"
    + _SEPARATOR
    + "std_msgs/Header\nbuiltin_interfaces/Time stamp\nstring frame_id"
    + _SEPARATOR
    + "geometry_msgs/Pose\ngeometry_msgs/Point position\n"
    "geometry_msgs/Quaternion orientation" + _SEPARATOR + "geometry_msgs/Point\nfloat64 x\n"
    "float64 y\nfloat64 z" + _SEPARATOR + "geometry_msgs/Quaternion\nfloat64 x\nfloat64 y\n"
    "float64 z\nfloat64 w"
)
# Definitions for the action topics the scores read, used only when a recording carries
# them with an empty schema (ROS 2 Jazzy's recorder does this for hidden action topics).
# The feedback layouts are Nav2's from Humble on.
_KNOWN_SCHEMAS = {
    "action_msgs/GoalStatusArray": _GOAL_STATUS,
    "nav2_msgs/NavigateToPoseFeedbackMessage": "unique_identifier_msgs/UUID goal_id\n"
    "NavigateToPoseFeedback feedback"
    + _SEPARATOR
    + _UUID
    + _SEPARATOR
    + "nav2_msgs/NavigateToPoseFeedback\n"
    + _NAV_FEEDBACK
    + _STAMPED_POSE,
    "nav2_msgs/NavigateThroughPosesFeedbackMessage": "unique_identifier_msgs/UUID goal_id\n"
    "NavigateThroughPosesFeedback feedback"
    + _SEPARATOR
    + _UUID
    + _SEPARATOR
    + "nav2_msgs/NavigateThroughPosesFeedback\n"
    + _NAV_FEEDBACK
    + "\nint16 number_of_poses_remaining"
    + _STAMPED_POSE,
}


def _decoder(schema: Schema | None, channel: Channel) -> Callable[[bytes], object]:
    """Return a decoder, working around type names the ROS 2 parser rejects.

    Action feedback types (``NavigateToPose_FeedbackMessage``) have an underscore the
    MCAP ROS 2 schema parser refuses; renaming them leaves the byte layout unchanged.
    An action topic recorded with no definition at all gets the one the scores know.
    """
    if schema is not None and not schema.data and channel.message_encoding == "cdr":
        name = _short_type(schema.name).replace("_Feedback", "Feedback")
        if name in _KNOWN_SCHEMAS:
            return decoder_for(
                dataclasses.replace(
                    schema, name=name, encoding="ros2msg", data=_KNOWN_SCHEMAS[name].encode()
                ),
                channel,
            )
    if schema is not None and schema.encoding == "ros2msg" and "_Feedback" in schema.name:
        schema = dataclasses.replace(
            schema,
            name=schema.name.replace("_Feedback", "Feedback"),
            data=schema.data.replace(b"_Feedback", b"Feedback"),
        )
    return decoder_for(schema, channel)


class _Budget:
    """Messages and bytes left to read."""

    def __init__(self, max_messages: int, max_bytes: int) -> None:
        self.messages = max_messages
        self.bytes = max_bytes

    def spend(self, size: int, messages: int = 1) -> None:
        self.messages -= messages
        self.bytes -= size
        if self.messages < 0:
            raise RecordingTooLargeError("The recording has more messages than max_messages.")
        if self.bytes < 0:
            raise RecordingTooLargeError("The recording has more data than max_bytes.")


def _count(reader: IO[bytes], limit: int) -> int:
    """Return how many bytes ``reader`` expands to, stopping once past ``limit``."""
    size = 0
    while block := reader.read(1024 * 1024):
        size += len(block)
        if size > limit:
            raise RecordingTooLargeError("Compressed data expands past the size limit.")
    return size


def _unpacker(compression: str) -> Callable[[IO[bytes]], IO[bytes]] | None:
    if compression == "lz4":
        import lz4.frame

        return lz4.frame.LZ4FrameFile
    return {
        "zstd": lambda stream: zstandard.ZstdDecompressor().stream_reader(
            stream, read_across_frames=True
        ),
        "bz2": bz2.BZ2File,
    }.get(compression)


def expanded_size(compression: str, data: bytes, limit: int) -> int:
    """Return the real expanded size of a compressed block, whatever its header declares."""
    unpack = _unpacker(compression)
    if unpack is None:  # stored as is
        if len(data) > limit:
            raise RecordingTooLargeError("A block of the recording is larger than the limit.")
        return len(data)
    with unpack(io.BytesIO(data)) as reader:
        return _count(reader, limit)


def _check_mcap_chunks(file: pathlib.Path) -> None:
    """Measure every chunk before a reader expands one."""
    with open(file, "rb") as stream:
        for record in StreamReader(stream, emit_chunks=True).records:  # nothing is expanded
            if isinstance(record, Chunk):
                expanded_size(record.compression, record.data, MAX_CHUNK_BYTES)


def _ros1_chunks(stream: IO[bytes]) -> Iterator[tuple[str, bytes]]:
    """Yield ``(compression, data)`` of each chunk record of a ROS 1 bag."""
    stream.readline()  # the version line
    while len(head := stream.read(4)) == 4:  # noqa: PLR2004 -- a record starts with a length
        header = stream.read(int.from_bytes(head, "little"))
        fields: dict[bytes, bytes] = {}
        while header:
            size = int.from_bytes(header[:4], "little")
            name, _, value = header[4 : 4 + size].partition(b"=")
            fields[name], header = value, header[4 + size :]
        length = int.from_bytes(stream.read(4), "little")
        if fields.get(b"op") != b"\x05":
            stream.seek(length, 1)
        elif length > MAX_CHUNK_BYTES:
            raise RecordingTooLargeError("The bag has an oversized chunk.")
        else:
            yield fields.get(b"compression", b"none").decode(), stream.read(length)


def _check_bag_blocks(path: pathlib.Path, ros_version: int, compression_mode: str) -> None:
    """Measure ROS 1 chunks, or per-message compressed ROS 2 rows, before they are expanded."""
    if ros_version == 1:
        with open(path, "rb") as stream:
            for compression, data in _ros1_chunks(stream):
                expanded_size(compression, data, MAX_CHUNK_BYTES)
    elif compression_mode.lower() == "message":
        for file in [path] if path.is_file() else sorted(path.glob("*.db3")):
            uri = f"{file.resolve().as_uri()}?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
                for (data,) in connection.execute("SELECT data FROM messages"):
                    expanded_size("zstd", data, MAX_CHUNK_BYTES)


def _channels_by_reading(
    file: pathlib.Path, stream: IO[bytes], budget: _Budget
) -> tuple[list[tuple[Schema | None, Channel]], tuple[int, int] | None]:
    """Return the channels and first/last message time of an unindexed file, within bounds."""
    stream.seek(0)
    channels: dict[int, tuple[Schema | None, Channel]] = {}
    first = last = None
    for schema, channel, message in make_reader(stream).iter_messages(log_time_order=False):
        budget.spend(len(message.data))
        channels[channel.id] = (schema, channel)
        first = message.log_time if first is None else min(first, message.log_time)
        last = message.log_time if last is None else max(last, message.log_time)
    return list(channels.values()), None if first is None else (first, last)


class _McapSource:
    def __init__(self, path: pathlib.Path, budget: _Budget) -> None:
        self.files = McapBag(path=path).mcap_files
        if not self.files:
            raise RecordingError(f"No .mcap files found at {path}")
        self.topics: dict[str, str] = {}
        self.span_ns: tuple[int, int] | None = None  # first and last message, all topics
        for file in self.files:
            self._index(file, budget)

    def _index(self, file: pathlib.Path, budget: _Budget) -> None:
        _check_mcap_chunks(file)
        with open(file, "rb") as stream:
            summary = make_reader(stream).get_summary()
            statistics = summary.statistics if summary is not None else None
            span = None
            if statistics is not None and statistics.message_count:
                span = (statistics.message_start_time, statistics.message_end_time)
            if summary is not None and summary.channels:
                pairs = [(summary.schemas.get(c.schema_id), c) for c in summary.channels.values()]
            else:
                pairs, span = _channels_by_reading(file, stream, budget)
            if span is not None:
                if self.span_ns is not None:
                    span = (min(span[0], self.span_ns[0]), max(span[1], self.span_ns[1]))
                self.span_ns = span
        for schema, channel in pairs:
            self.topics[channel.topic] = schema.name if schema else ""

    def messages(self, topics: list[str], budget: _Budget) -> Iterator[tuple[str, int, object]]:
        """Yield ``(topic, log_ns, message)``; the message is None if it cannot be decoded."""
        for file in self.files:
            decoders: dict[int, Callable[[bytes], object]] = {}
            with open(file, "rb") as stream:
                reader = make_reader(stream)
                for schema, channel, message in reader.iter_messages(topics, log_time_order=False):
                    budget.spend(len(message.data))
                    try:
                        if channel.id not in decoders:
                            decoders[channel.id] = _decoder(schema, channel)
                        decoded = decoders[channel.id](message.data)
                    except Exception:
                        decoded = None
                    yield channel.topic, message.log_time, decoded


class _BagSource:
    def __init__(self, path: pathlib.Path, ros_version: int) -> None:
        self.reader = bags.open_reader(path, ros_version)
        info = self.reader.info
        _check_bag_blocks(path, ros_version, info.compression_mode)
        self.files = [path] if path.is_file() else sorted(p for p in path.iterdir() if p.is_file())
        self.topics = {topic.name: topic.type_name for topic in info.topics}
        self.span_ns = (info.start_ns, info.end_ns) if 0 < info.start_ns < info.end_ns else None

    def _decoder(self, topic: str) -> Callable[[bytes], object]:
        """Return a decoder from the schema the bag carries, as for an MCAP channel."""
        info = self.reader.info.topic(topic)
        ros1 = self.reader.info.ros_version == 1
        schema = Schema(
            id=0,
            name=info.type_name,
            encoding="ros1msg" if ros1 else "ros2msg",
            data=self.reader.definition(topic).encode(),
        )
        channel = Channel(
            id=0,
            schema_id=0,
            topic=topic,
            message_encoding="ros1" if ros1 else "cdr",
            metadata={},
        )
        return _decoder(schema, channel)

    def messages(self, topics: list[str], budget: _Budget) -> Iterator[tuple[str, int, object]]:
        """Yield ``(topic, log_ns, message)``; the message is None if it cannot be decoded.

        Messages are read as bytes and decoded one by one, so a malformed one costs only
        itself, and bytes are counted before anything is deserialized.
        """
        for topic in topics:
            budget.spend(0, self.reader.info.topic(topic).message_count)
            try:
                decode = self._decoder(topic)
            except Exception:
                decode = None
            try:
                for _, log_ns, data in self.reader.raw_messages([topic], None, None):
                    budget.spend(len(data), messages=0)
                    try:
                        message = None if decode is None else decode(data)
                    except Exception:
                        message = None
                    yield topic, log_ns, message
            except RecordingError:
                raise
            except Exception:  # the storage itself failed part way
                yield topic, 0, None


def _bag_version(path: pathlib.Path) -> int | None:
    if path.suffix == ".bag":
        return 1
    if ".db3" in path.suffixes or (path.is_dir() and any(path.glob("*.db3*"))):
        return 2
    return None


def _check_expanded_size(path: pathlib.Path, max_bytes: int) -> None:
    """Refuse compressed files that expand past ``max_bytes``, before anything expands them.

    The shared decompressors write the whole result to disk with no limit of their own.
    """
    left = max_bytes
    for file in sorted(path.glob("*.zstd")) if path.is_dir() else [path]:
        if file.suffix != ".zstd":
            continue
        with open(file, "rb") as stream, _unpacker("zstd")(stream) as reader:
            left -= _count(reader, left)


def _open(path: pathlib.Path, budget: _Budget) -> "_McapSource | _BagSource":
    if not path.exists():
        raise RecordingError(f"No such recording: {path}")
    version = _bag_version(path)
    try:
        _check_expanded_size(path, budget.bytes)
        return _McapSource(path, budget) if version is None else _BagSource(path, version)
    except (RecordingError, ImportError):
        raise
    except Exception as error:
        raise RecordingError(f"Cannot read {path}: {error}") from error


def _digest(files: list[pathlib.Path]) -> str:
    digests = []
    for file in files:
        digest = hashlib.sha256()
        with open(file, "rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
        digests.append(digest.hexdigest())
    return (
        digests[0] if len(digests) == 1 else hashlib.sha256("".join(digests).encode()).hexdigest()
    )


# -- message -> numbers ---------------------------------------------------------------


def _seconds(stamp: object) -> float | None:
    """Return a header stamp in seconds; a zero stamp means unstamped."""
    sec = getattr(stamp, "sec", getattr(stamp, "secs", 0))
    nanosec = getattr(stamp, "nanosec", getattr(stamp, "nsecs", 0))
    return sec + nanosec / 1e9 if sec or nanosec else None


def _frame(name: str) -> str:
    return name.lstrip("/")


def _pose(position: object, rotation: object) -> frames.Pose:
    pose = (
        float(position.x),
        float(position.y),
        frames.yaw_of(rotation.x, rotation.y, rotation.z, rotation.w),
    )
    if not all(map(math.isfinite, pose)):
        raise ValueError("non-finite pose")
    return pose


def _goal_id(uuid: object) -> bytes:
    return bytes(bytearray(uuid))


# Each extractor yields (series key, header stamp or None, payload tuple).
Rows = Iterator[tuple[str, float | None, tuple]]


def _tf(message: object) -> Rows:
    for item in message.transforms:
        parent, child = _frame(item.header.frame_id), _frame(item.child_frame_id)
        pose = _pose(item.transform.translation, item.transform.rotation)
        yield "tf", _seconds(item.header.stamp), (parent, child, pose)


def _odometry(message: object) -> tuple:
    twist = message.twist.twist
    pose = _pose(message.pose.pose.position, message.pose.pose.orientation)
    speed = math.hypot(twist.linear.x, twist.linear.y)
    return pose, speed, float(twist.angular.z)


def _odom(message: object) -> Rows:
    frame = _frame(message.header.frame_id)
    child = _frame(message.child_frame_id)
    yield "odom", _seconds(message.header.stamp), (*_odometry(message), child, frame)


def _truth(message: object) -> Rows:
    frame = _frame(message.header.frame_id)
    child = _frame(message.child_frame_id)
    yield "truth", _seconds(message.header.stamp), (_odometry(message)[0], child, frame)


def _velocity(key: str) -> Callable[[object], Rows]:
    def extract(message: object) -> Rows:
        stamped = hasattr(message, "twist")
        twist = message.twist if stamped else message
        stamp = _seconds(message.header.stamp) if stamped else None
        speed = math.hypot(twist.linear.x, twist.linear.y)
        yield key, stamp, (speed, float(twist.angular.z))

    return extract


def _status(key: str) -> Callable[[object], Rows]:
    def extract(message: object) -> Rows:
        for item in message.status_list:
            info = item.goal_info
            payload = (_goal_id(info.goal_id.uuid), int(item.status), _seconds(info.stamp))
            yield key, None, payload

    return extract


def _feedback(message: object) -> Rows:
    count = int(message.feedback.number_of_recoveries)
    yield "feedback", None, (_goal_id(message.goal_id.uuid), count)


def _plan(key: str) -> Callable[[object], Rows]:
    def extract(message: object) -> Rows:
        poses = message.poses
        step = max(1, math.ceil(len(poses) / MAX_PLAN_POINTS))
        kept = list(range(0, len(poses), step))
        if poses and kept[-1] != len(poses) - 1:
            kept.append(len(poses) - 1)
        points = [(float(poses[i].pose.position.x), float(poses[i].pose.position.y)) for i in kept]
        if points and np.isfinite(points).all():
            yield key, _seconds(message.header.stamp), (_frame(message.header.frame_id), points)

    return extract


def _located(key: str) -> Callable[[object], Rows]:
    def extract(message: object) -> Rows:
        pose = message.pose.pose
        payload = (_pose(pose.position, pose.orientation), _frame(message.header.frame_id))
        yield key, _seconds(message.header.stamp), payload

    return extract


def _goal(message: object) -> Rows:
    pose = _pose(message.pose.position, message.pose.orientation)
    yield "goal_pose", _seconds(message.header.stamp), (_frame(message.header.frame_id), pose[:2])


def _collision(message: object) -> Rows:
    yield "collision", None, (int(message.action_type), str(message.polygon_name))


def _rosout(message: object) -> Rows:
    # ROS 2 stamps log lines from the system clock even under sim time, so the stamp is
    # on no clock the recording shares: the recorder's log time places the line instead.
    if "collision_monitor" in message.name:
        yield "rosout", None, (str(message.msg),)


def _scan(message: object) -> Rows:
    ranges = np.asarray(message.ranges, dtype=float)
    valid = ranges[
        np.isfinite(ranges) & (ranges >= message.range_min) & (ranges <= message.range_max)
    ]
    if valid.size:
        yield "scan", _seconds(message.header.stamp), (float(valid.min()),)


def _behavior_tree(message: object) -> Rows:
    published = _seconds(message.timestamp)
    for change in message.event_log:
        payload = (str(change.node_name), str(change.previous_status), str(change.current_status))
        # Each transition has its own time; a batch may be published well after them. Nav2
        # stamps transitions from the system clock and the message from the node's clock,
        # so under sim time a transition's stamp is on no clock the recording shares.
        stamp = _seconds(change.timestamp)
        same_clock = stamp and (not published or abs(stamp - published) <= BT_BATCH_S)
        yield "bt_log", stamp if same_clock else published or None, payload


EXTRACTORS: dict[str, Callable[[object], Rows]] = {
    "tf": _tf,
    "odom": _odom,
    "truth": _truth,
    "cmd_vel": _velocity("cmd"),
    "cmd_vel_smoothed": _velocity("cmd_smoothed"),
    "nav_status": _status("status"),
    "nav_through_status": _status("status"),
    "nav_feedback": _feedback,
    "nav_through_feedback": _feedback,
    "plan": _plan("plan"),
    "received_plan": _plan("received_plan"),
    "transformed_plan": _plan("transformed_plan"),
    "amcl_pose": _located("amcl_pose"),
    "rtabmap_pose": _located("rtabmap_pose"),
    "goal_pose": _goal,
    "collision_state": _collision,
    "rosout": _rosout,
    "scan": _scan,
    "bt_log": _behavior_tree,
    "spin_status": _status("spin_status"),
    "backup_status": _status("backup_status"),
    "wait_status": _status("wait_status"),
}


# -- reading --------------------------------------------------------------------------


class _Collector:
    """Rows as read, still with their two clocks, thinned where the rate is high."""

    def __init__(self, map_frame: str, odom_frame: str) -> None:
        self.frames = (map_frame, odom_frame)
        self.rows: list[tuple[str, float | None, float, tuple]] = []
        self._last: dict[object, float] = {}
        self._map_odom: frames.Pose | None = None

    def add(self, key: str, stamp: float | None, log: float, payload: tuple) -> None:
        when = stamp if stamp is not None else log
        if key == "tf":
            parent, child, pose = payload
            if (parent, child) == self.frames:
                if pose != self._map_odom:  # republished unchanged at a high rate
                    self._map_odom = pose
                    self.rows.append(("map_odom", stamp, log, (pose,)))
                return
            if parent != self.frames[1] or self._too_soon((key, child), when):
                return
        elif key in ("odom", "truth") and self._too_soon(key, when):
            return
        self.rows.append((key, stamp, log, payload))

    def _too_soon(self, key: object, when: float) -> bool:
        if abs(when - self._last.get(key, -math.inf)) < POSE_SPACING_S:
            return True
        self._last[key] = when
        return False


def _log_to_stamp(rows: list[tuple]) -> Callable[[float], float] | None:
    """Return the function taking a log time onto the header stamps' clock, if there is one.

    None when nothing but ``map -> odom`` (which AMCL future-dates) is stamped.
    """
    pairs = sorted(
        (log, stamp - log) for key, stamp, log, _ in rows if stamp is not None and key != "map_odom"
    )
    if not pairs:
        return None
    if max(abs(offset) for _, offset in pairs) < CLOCKS_AGREE_WITHIN_S:
        return lambda log: log
    logs, offsets = map(np.asarray, zip(*pairs, strict=True))
    return lambda log: log + float(np.interp(log, logs, offsets))


def _on_one_clock(rows: list[tuple]) -> list[tuple[str, float, tuple]]:
    convert = _log_to_stamp(rows)
    timed = []
    for key, stamp, log, payload in rows:
        if convert is None:  # no usable stamps: everything is on the recorder's clock
            when = log
            if key.endswith("status"):  # its accept stamp is on the other clock: unusable
                timed.append((key, when, (*payload[:2], None)))
                continue
        elif stamp is None:
            when = convert(log)
        elif key == "map_odom":
            when = min(stamp, convert(log))  # it applies from when it was published
        else:
            when = stamp
        timed.append((key, when, payload))
    return timed


def read(path: str | pathlib.Path, options: ReadOptions) -> Recording:
    """Read the recording at ``path`` into a :class:`Recording`.

    Raises:
        RecordingError: If ``path`` is not a readable recording.
        RecordingTooLargeError: If it exceeds a bound.

    """
    path = pathlib.Path(path)
    source = _open(path, _Budget(options.max_messages, options.max_bytes))
    found, wanted = resolve(source.topics, options.topics, options.namespace)
    roles_of: dict[str, list[str]] = {}
    for role, topic in found.items():
        roles_of.setdefault(topic, []).append(role)
    collector = _Collector(options.map_frame, options.odom_frame)
    unreadable: set[str] = set()
    decoded: set[str] = set()  # roles with at least one readable message
    try:
        budget = _Budget(options.max_messages, options.max_bytes)
        for topic, log_ns, message in source.messages(sorted(roles_of), budget) if roles_of else ():
            for role in roles_of[topic]:
                try:
                    if message is None:
                        raise ValueError("undecodable")
                    for key, stamp, payload in EXTRACTORS[role](message):
                        collector.add(key, stamp, log_ns / 1e9, payload)
                    decoded.add(role)
                except (AttributeError, TypeError, ValueError, OverflowError):
                    unreadable.add(topic)
    except RecordingError:
        raise
    except Exception as error:
        raise RecordingError(f"Cannot read {path}: {error}") from error
    notes = _keep_frame(collector, "truth", found.get("truth"), options.map_frame)
    notes += _keep_frame(collector, "truth", found.get("truth"), options.base_frame, "of")
    notes += _keep_frame(collector, "odom", found.get("odom"), options.odom_frame)
    notes += _keep_frame(collector, "odom", found.get("odom"), options.base_frame, "of")
    for role in ("amcl_pose", "rtabmap_pose"):
        notes += _keep_frame(collector, role, found.get(role), options.map_frame)
    series, edges, duration = _timeline(collector.rows, options.max_duration_s)
    series, edges, duration = _widen(
        (series, edges, duration), collector.rows, getattr(source, "span_ns", None), options
    )
    stamps = [s for k, s, _, _ in collector.rows if s is not None and k != "map_odom"]
    # A topic nothing could be read from is as good as absent: fallbacks then apply.
    usable = {r: t for r, t in found.items() if t not in unreadable or r in decoded}
    return Recording(
        topics=usable,
        wanted=wanted,
        sha256=_digest(source.files),
        duration_s=duration,
        clock="sim" if stamps and max(stamps) < SIM_CLOCK_BELOW_S else "wall",
        series=series,
        edges=edges,
        unreadable=unreadable,
        notes=[hint, *notes]
        if (hint := namespace_hint(source.topics, options.namespace))
        else notes,
    )


def _keep_frame(
    collector: "_Collector", key: str, topic: str | None, frame: str | None, what: str = "in"
) -> list[str]:
    """Strip the last field off ``key`` rows; drop them all if one names another frame.

    ``frame`` of None accepts any frame. ``what`` words the note: "in" or "of".
    """
    if frame is None:
        collector.rows = [
            (k, stamp, log, payload[:-1]) if k == key else (k, stamp, log, payload)
            for k, stamp, log, payload in collector.rows
        ]
        return []
    others = sorted({row[3][-1] for row in collector.rows if row[0] == key} - {frame, ""})
    collector.rows = [
        (k, stamp, log, payload[:-1]) if k == key else (k, stamp, log, payload)
        for k, stamp, log, payload in collector.rows
        if k != key or not others
    ]
    if not others:
        return []
    return [
        f"{topic}: poses are {what} frame '{others[0]}', not '{frame}'; "
        "they are not used as if they were"
    ]


def _widen(
    timeline: tuple[dict[str, list[tuple]], dict[str, list[tuple]], float],
    rows: list[tuple],
    span_ns: tuple[int, int] | None,
    options: ReadOptions,
) -> tuple[dict[str, list[tuple]], dict[str, list[tuple]], float]:
    """Stretch the timeline to the whole recording, not just the messages kept for scoring.

    Time zero is the recording's first message and its end the last, whichever topics
    they were on; a scoring input that covers only part of that is partial.
    """
    series, edges, duration = timeline
    if span_ns is None:
        return timeline
    if rows:
        lead = max(min(row[2] for row in rows) - span_ns[0] / 1e9, 0.0)
        tail = max(span_ns[1] / 1e9 - max(row[2] for row in rows), 0.0)
    else:  # nothing kept for scoring, but the recording still has a length
        lead, tail = 0.0, (span_ns[1] - span_ns[0]) / 1e9
    if duration + lead + tail > options.max_duration_s:
        raise RecordingTooLargeError("The recording spans more time than max_duration_s.")
    if lead:
        series = {
            key: [
                (round(r[0] + lead, 6), *r[1:3], round(r[3] + lead, 6), *r[4:])
                if key.endswith("status") and r[3] is not None
                else (round(r[0] + lead, 6), *r[1:])
                for r in kept
            ]
            for key, kept in series.items()
        }
        edges = {k: [(round(t + lead, 6), pose) for t, pose in v] for k, v in edges.items()}
    return series, edges, duration + lead + tail


def _timeline(
    rows: list[tuple], max_duration_s: float
) -> tuple[dict[str, list[tuple]], dict[str, list[tuple]], float]:
    """Sort the rows on one clock, from zero: (series, odom edges, duration)."""
    timed = sorted(_on_one_clock(rows), key=lambda row: row[1])
    start = timed[0][1] if timed else 0.0
    duration = timed[-1][1] - start if timed else 0.0
    if duration > max_duration_s:
        raise RecordingTooLargeError("The recording spans more time than max_duration_s.")
    series: dict[str, list[tuple]] = {}
    edges: dict[str, list[tuple]] = {}
    for key, when, payload in timed:
        t = round(when - start, 6)
        if key == "tf":
            edges.setdefault(payload[1], []).append((t, payload[2]))
            continue
        row = (t, *payload)
        if key.endswith("status") and payload[2] is not None:  # the accept stamp, same origin
            row = (*row[:3], round(payload[2] - start, 6))
        series.setdefault(key, []).append(row)
    return series, edges, round(duration, 6)
