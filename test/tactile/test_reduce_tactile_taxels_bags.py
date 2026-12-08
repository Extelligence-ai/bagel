"""Taxel input from ROS 1 .bag and ROS 2 .db3 through Bagel's bag readers (SYNTHETIC data).

The bags are written here with `rosbags` from the same models as the committed MCAP
fixtures (test/tactile/synthetic_taxels.py). Both vendor types are custom: the bags
carry their definitions (ROS 1 connection headers, rosbag2 v8 metadata), which is all
Bagel's readers need. Modelled values, not sensor data.
"""

import pathlib

import numpy as np
import pyarrow.parquet as pq
import pytest

pytest.importorskip("rosbags")

from rosbags.rosbag1 import Writer as Rosbag1Writer
from rosbags.rosbag2 import StoragePlugin
from rosbags.rosbag2 import Writer as Rosbag2Writer
from rosbags.typesys import Stores, get_types_from_msg, get_typestore

from bagel_mcp import bags
from bagel_mcp.pipeline import base
from test.tactile import synthetic_taxels as synth

SECOND = synth.SECOND
XELA_TYPES = {
    "xela_server_ros2/msg/SensStream": "xela_server_ros2/SensorFull[] sensors\n",
    "xela_server_ros2/msg/SensorFull": (
        "uint32 message\nfloat64 time\nstring model\nuint8 sensor_pos\n"
        "xela_server_ros2/Taxel[] taxels\nxela_server_ros2/Forces[] forces\n"
    ),
    "xela_server_ros2/msg/Taxel": "uint16 x\nuint16 y\nuint16 z\n",
    "xela_server_ros2/msg/Forces": "float32 x\nfloat32 y\nfloat32 z\n",
}
PAPILLARRAY_TYPES = {
    "papillarray_ros_v2/msg/SensorState": synth.PAPILLARRAY_MSGDEF.split("=" * 80)[0],
    "papillarray_ros_v2/msg/PillarState": synth.PAPILLARRAY_MSGDEF.split(
        "MSG: papillarray_ros_v2/PillarState\n"
    )[1],
}


def _register(store: object, definitions: dict[str, str]) -> None:
    types: dict = {}
    for name, text in definitions.items():
        types.update(get_types_from_msg(text, name))
    store.register(types)


def write_papillarray_bag(path: pathlib.Path) -> pathlib.Path:
    """ROS 1 .bag: the hand-serialized ROS 1 messages of the MCAP fixture's model."""
    store = get_typestore(Stores.ROS1_NOETIC)
    _register(store, PAPILLARRAY_TYPES)
    rng = np.random.default_rng(20261207)
    with Rosbag1Writer(path) as writer:
        state = writer.add_connection(
            "/hub_0/sensor_0", "papillarray_ros_v2/msg/SensorState", typestore=store
        )
        status = writer.add_connection("/status", "std_msgs/msg/String", typestore=store)
        for i in range(int(synth.DURATION_S * synth.PAPILLARRAY_HZ)):
            t = i / synth.PAPILLARRAY_HZ
            ts = synth.START_NS + round(t * SECOND)
            forces = synth.papillarray_forces(t, synth.PAPILLARRAY_PHASE, rng)
            writer.write(state, ts, synth.papillarray_message(i, ts, t, forces))
            if i % (synth.PAPILLARRAY_HZ // 10) == 0:
                text = store.types["std_msgs/msg/String"](data=f"tick {i}")
                writer.write(status, ts + 1, store.serialize_ros1(text, "std_msgs/msg/String"))
    return path


def write_xela_db3(path: pathlib.Path) -> pathlib.Path:
    """ROS 2 .db3 bag (rosbag2 v8, definitions embedded) of the XELA model."""
    store = get_typestore(Stores.ROS2_HUMBLE)
    _register(store, XELA_TYPES)
    t = store.types
    rng = np.random.default_rng(20261206)
    writer = Rosbag2Writer(path, version=8, storage_plugin=StoragePlugin.SQLITE3)
    with writer:
        sens = writer.add_connection(
            "/xServTopic", "xela_server_ros2/msg/SensStream", typestore=store
        )
        status = writer.add_connection("/status", "std_msgs/msg/String", typestore=store)
        for i in range(int(synth.DURATION_S * synth.XELA_HZ)):
            ts_s = i / synth.XELA_HZ
            ts = synth.START_NS + round(ts_s * SECOND)
            sensors = []
            for pos, phase in synth.XELA_PHASES.items():
                values = synth.xela_values(ts_s, phase, rng)
                taxels = [t["xela_server_ros2/msg/Taxel"](x=x, y=y, z=z) for x, y, z in values]
                sensors.append(
                    t["xela_server_ros2/msg/SensorFull"](
                        message=i,
                        time=1_700_000_000.0 + ts_s,
                        model="uSPa44",
                        sensor_pos=pos,
                        taxels=taxels,
                        forces=[],
                    )
                )
            msg = t["xela_server_ros2/msg/SensStream"](sensors=sensors)
            writer.write(sens, ts, store.serialize_cdr(msg, "xela_server_ros2/msg/SensStream"))
            if i % 10 == 0:
                text = t["std_msgs/msg/String"](data=f"tick {i}")
                writer.write(status, ts + 1, store.serialize_cdr(text, "std_msgs/msg/String"))
    return path


def _run(path: pathlib.Path, sensors: list[dict]) -> list[pathlib.Path]:
    config = {
        "name": "tactile_taxels",
        "site": "lab",
        "asset": "gripper",
        "path": str(path),
        "allow_failure": False,
        "cadence": {"topic": "/status", "when": "once_at_end"},
        "tasks": [
            {
                "module": "bagel_mcp.pipeline.tasks.reduce.tactile_taxels",
                "args": {"sensors": sensors},
            }
        ],
    }
    return base.Pipeline.build(config).run_all()


def _counts(path: pathlib.Path, ros_version: int) -> dict[str, int]:
    reader = bags.open_reader(path, ros_version)
    try:
        return {t.name: t.message_count for t in reader.info.topics}
    finally:
        reader.close()


@pytest.mark.parametrize(
    ("ros_version", "name", "topic", "sensors", "expected_ids"),
    [
        (
            1,
            "papillarray.bag",
            "/hub_0/sensor_0",
            [{"topic": "/hub_0/sensor_0", "sensor_model": "papillarray", "sensor_id": "PTS-BAG"}],
            {"PTS-BAG"},
        ),
        (
            2,
            "xela_db3",
            "/xServTopic",
            [
                {
                    "topic": "/xServTopic",
                    "sensor_model": "xela_uskin",
                    "sensor_id": "XELA-DB3-{sensor_pos}",
                }
            ],
            {"XELA-DB3-1", "XELA-DB3-2"},
        ),
    ],
)
def test_bag_input_reduces_to_the_same_format(  # noqa: PLR0913
    tmp_path: pathlib.Path,
    ros_version: int,
    name: str,
    topic: str,
    sensors: list[dict],
    expected_ids: set[str],
) -> None:
    writer = write_papillarray_bag if ros_version == 1 else write_xela_db3
    source = writer(tmp_path / name)
    produced = _run(source, sensors)
    reduced = produced[0]
    if ros_version == 1:
        assert reduced.suffix == ".bag" and reduced.is_file()
    else:
        assert reduced.is_dir()  # a ROS 2 bag directory, like the input
    before, after = _counts(source, ros_version), _counts(reduced, ros_version)
    assert set(after) == set(before)
    assert after["/status"] == before["/status"]
    assert 0 < after[topic] < before[topic]

    tables = {p.name.split(".")[-2]: p for p in produced if p.suffix == ".parquet"}
    frames = pq.read_table(tables["tactile_taxel_frames"], partitioning=None).to_pylist()
    assert {f["sensor_id"] for f in frames} == expected_ids
    events = pq.read_table(tables["tactile_events"], partitioning=None).to_pylist()
    for sensor_id in expected_ids:
        types = [e["event_type"] for e in events if e["sensor_id"] == sensor_id]
        assert types.count("contact") == 1 and types.count("release") == 1, sensor_id
        assert "slip" in types, sensor_id
    if ros_version == 1:  # header stamps through the ROS 1 reader; vendor flags kept
        assert frames[0]["timestamp_ns"] == synth.START_NS
        assert any(f["vendor_slip"] for f in frames)
