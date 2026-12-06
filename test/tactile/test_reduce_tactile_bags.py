"""ROS 1 .bag and ROS 2 .db3 input through Bagel's bag readers (SYNTHETIC frames).

The bags are written here with `rosbags` from the same renderer as the committed MCAP
fixture (test/tactile/synthetic.py): rendered frames, not sensor data.
"""

import pathlib

import numpy as np
import pyarrow.parquet as pq
import pytest

pytest.importorskip("cv2")
pytest.importorskip("rosbags")

import cv2
from rosbags.rosbag1 import Writer as Rosbag1Writer
from rosbags.rosbag2 import StoragePlugin
from rosbags.rosbag2 import Writer as Rosbag2Writer
from rosbags.typesys import Stores, get_typestore

from bagel_mcp import bags
from bagel_mcp.pipeline import base
from test.tactile import synthetic

SECOND = 1_000_000_000
SENSORS = [
    {"topic": "/digit/image_raw", "sensor_model": "digit", "sensor_id": "DIGIT-BAG"},
    {
        "topic": "/gelsight/image/compressed",
        "sensor_model": "gelsight_mini",
        "sensor_id": "GS-BAG",
    },
]


def _messages() -> list[tuple[int, str, np.ndarray]]:
    rng = np.random.default_rng(7)
    out = []
    for i in range(int(synthetic.DURATION_S * 30)):
        t = i / 30
        frame = synthetic.render(t, synthetic.DIGIT_PHASE, 48, 36, rng)
        out.append((synthetic.START_NS + round(t * SECOND), "/digit/image_raw", frame))
    for i in range(int(synthetic.DURATION_S * 25)):
        t = i / 25 + 0.013
        frame = synthetic.render(t, synthetic.GELSIGHT_PHASE, 64, 48, rng)
        out.append((synthetic.START_NS + round(t * SECOND), "/gelsight/image/compressed", frame))
    for i in range(int(synthetic.DURATION_S * 10)):
        out.append((synthetic.START_NS + round(i / 10 * SECOND) + 7_000_000, "/status", None))
    return sorted(out, key=lambda m: (m[0], m[1]))


def write_bag(path: pathlib.Path, ros_version: int) -> pathlib.Path:
    """Write the synthetic tactile log as a ROS 1 .bag or a ROS 2 .db3 bag."""
    store = get_typestore(Stores.ROS1_NOETIC if ros_version == 1 else Stores.ROS2_HUMBLE)
    t = store.types
    image, compressed, string = (
        "sensor_msgs/msg/Image",
        "sensor_msgs/msg/CompressedImage",
        "std_msgs/msg/String",
    )
    serialize = store.serialize_ros1 if ros_version == 1 else store.serialize_cdr
    writer = (
        Rosbag1Writer(path)
        if ros_version == 1
        else Rosbag2Writer(path, version=8, storage_plugin=StoragePlugin.SQLITE3)
    )
    with writer:
        connections = {
            "/digit/image_raw": (
                writer.add_connection("/digit/image_raw", image, typestore=store),
                image,
            ),
            "/gelsight/image/compressed": (
                writer.add_connection("/gelsight/image/compressed", compressed, typestore=store),
                compressed,
            ),
            "/status": (writer.add_connection("/status", string, typestore=store), string),
        }
        for seq, (ts, topic, frame) in enumerate(_messages()):
            stamp = t["builtin_interfaces/msg/Time"](sec=ts // SECOND, nanosec=ts % SECOND)
            header_args = {"stamp": stamp, "frame_id": "tactile"}
            if ros_version == 1:
                header_args["seq"] = seq
            header = t["std_msgs/msg/Header"](**header_args)
            connection, type_name = connections[topic]
            if topic == "/digit/image_raw":
                h, w = frame.shape[:2]
                msg = t[image](
                    header=header, height=h, width=w, encoding="rgb8", is_bigendian=0,
                    step=w * 3, data=frame.reshape(-1),
                )  # fmt: skip
            elif topic == "/gelsight/image/compressed":
                ok, jpeg = cv2.imencode(".jpg", cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))
                msg = t[compressed](header=header, format="jpeg", data=jpeg.reshape(-1))
            else:
                msg = t[string](data=f"tick {seq}")
            writer.write(connection, ts, serialize(msg, type_name))
    return path


def _run(path: pathlib.Path) -> list[pathlib.Path]:
    config = {
        "name": "tactile_reduce",
        "site": "lab",
        "asset": "gripper",
        "path": str(path),
        "allow_failure": False,
        "cadence": {"topic": "/status", "when": "once_at_end"},
        "tasks": [
            {"module": "bagel_mcp.pipeline.tasks.reduce.tactile", "args": {"sensors": SENSORS}}
        ],
    }
    return base.Pipeline.build(config).run_all()


def _counts(path: pathlib.Path, ros_version: int) -> dict[str, int]:
    reader = bags.open_reader(path, ros_version)
    try:
        return {t.name: t.message_count for t in reader.info.topics}
    finally:
        reader.close()


@pytest.mark.parametrize(("ros_version", "name"), [(1, "tactile.bag"), (2, "tactile_db3")])
def test_bag_input_reduces_to_the_same_format(
    tmp_path: pathlib.Path, ros_version: int, name: str
) -> None:
    source = write_bag(tmp_path / name, ros_version)
    produced = _run(source)
    reduced = produced[0]
    if ros_version == 1:
        assert reduced.suffix == ".bag" and reduced.is_file()
    else:
        assert reduced.is_dir()  # a ROS 2 bag directory, like the input
    before, after = _counts(source, ros_version), _counts(reduced, ros_version)
    assert set(after) == set(before)  # same topics
    assert after["/status"] == before["/status"]  # non-tactile topic passes through
    for topic in ("/digit/image_raw", "/gelsight/image/compressed"):
        assert 0 < after[topic] < before[topic], topic

    tables = {p.name.split(".")[-2]: p for p in produced if p.suffix == ".parquet"}
    frames = pq.read_table(tables["tactile_frames"], partitioning=None).to_pylist()
    digit = [f for f in frames if f["sensor_id"] == "DIGIT-BAG"]
    assert digit[0]["timestamp_ns"] == synthetic.START_NS  # header stamp
    assert (digit[0]["width"], digit[0]["height"], digit[0]["encoding"]) == (48, 36, "rgb8")
    events = pq.read_table(tables["tactile_events"], partitioning=None).to_pylist()
    for sensor_id in ("DIGIT-BAG", "GS-BAG"):
        types = [e["event_type"] for e in events if e["sensor_id"] == sensor_id]
        assert types == ["contact", "slip", "release"], sensor_id
