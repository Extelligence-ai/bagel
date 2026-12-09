"""query_messages over array-typed message fields, through the MCP tool call.

An NL eval saw `query_messages` fail with "Unable to serialize unknown type:
numpy.ndarray": `to_df()` turns LIST/ARRAY columns into numpy arrays, which the MCP
layer can't serialize. These tests call the tool the way a client does (FastMCP
`call_tool`, which serializes the result) on a ROS 2 MCAP with fixed-size arrays
(covariance), an image's `uint8[] data`, and a list of nested messages.
"""

import asyncio
import json
import math
import pathlib
from typing import Any

import pytest
from mcap_ros2.writer import Writer as Ros2Writer

from bagel_mcp import server
from bagel_mcp.settings import settings

START_NS = 1_700_000_000_000_000_000
SECOND = 1_000_000_000
WIDTH, HEIGHT = 64, 48

HEADER_DEPS = """
================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
"""
IMU_MSGDEF = (
    "std_msgs/Header header\n"
    "float64[9] orientation_covariance\n"
    "float64[] readings\n"
    "Point[] points\n"
    + HEADER_DEPS
    + "================================================================================\n"
    "MSG: test_msgs/Point\nfloat64 x\nfloat64 y\n"
)
IMAGE_MSGDEF = (
    "std_msgs/Header header\nuint32 height\nuint32 width\nstring encoding\n"
    "uint8 is_bigendian\nuint32 step\nuint8[] data\n" + HEADER_DEPS
)


def _header(stamp: int) -> dict:
    return {"stamp": {"sec": stamp // SECOND, "nanosec": stamp % SECOND}, "frame_id": "base"}


@pytest.fixture(scope="module")
def recording(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    path = tmp_path_factory.mktemp("arrays") / "arrays.mcap"
    with path.open("wb") as stream:
        writer = Ros2Writer(stream)
        imu = writer.register_msgdef("test_msgs/msg/Imu", IMU_MSGDEF.strip())
        image = writer.register_msgdef("sensor_msgs/msg/Image", IMAGE_MSGDEF.strip())
        for i in range(3):
            stamp = START_NS + i * SECOND // 10
            writer.write_message(
                topic="/imu",
                schema=imu,
                message={
                    "header": _header(stamp),
                    "orientation_covariance": [
                        float(i),
                        0.0,
                        0.0,
                        0.0,
                        1.0,
                        0.0,
                        0.0,
                        0.0,
                        math.nan,
                    ],
                    "readings": [0.5 * i, math.inf],
                    "points": [{"x": 1.0, "y": 2.0}, {"x": 3.0, "y": float(i)}],
                },
                log_time=stamp,
                publish_time=stamp,
            )
            writer.write_message(
                topic="/camera",
                schema=image,
                message={
                    "header": _header(stamp),
                    "height": HEIGHT,
                    "width": WIDTH,
                    "encoding": "mono8",
                    "is_bigendian": 0,
                    "step": WIDTH,
                    "data": bytes([i]) * (WIDTH * HEIGHT),
                },
                log_time=stamp,
                publish_time=stamp,
            )
        writer.finish()
    return path


def _call(path: pathlib.Path, topic: str, sql: str) -> list[dict[str, Any]]:
    """Call query_messages through FastMCP, as an MCP client does, and decode the text."""
    contents, structured = asyncio.run(
        server.server.call_tool(
            "query_messages", {"path": str(path), "sql_statement": sql, "topic": topic}
        )
    )
    assert structured is not None
    # The text blocks are what a client without structured output reads.
    assert all(json.loads(block.text) is not None for block in contents)
    return structured["result"]


def test_fixed_and_variable_arrays_and_nested_lists(recording: pathlib.Path) -> None:
    rows = _call(
        recording,
        "/imu",
        'SELECT "/imu".orientation_covariance AS cov, "/imu".readings AS readings, '
        '"/imu".points AS points FROM "/imu" ORDER BY timestamp_seconds',
    )
    assert len(rows) == 3
    assert rows[1]["cov"][:8] == [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    assert rows[1]["readings"][0] == 0.5
    assert rows[2]["points"] == [{"x": 1.0, "y": 2.0}, {"x": 3.0, "y": 2.0}]
    # Non-finite floats inside arrays serialize like a non-finite float column.
    scalar = _call(
        recording, "/imu", "SELECT 'nan'::DOUBLE AS n, 'inf'::DOUBLE AS i FROM \"/imu\" LIMIT 1"
    )
    assert rows[0]["cov"][8] == scalar[0]["n"]
    assert rows[0]["readings"][1] == scalar[0]["i"]


def test_whole_message_select_star(recording: pathlib.Path) -> None:
    rows = _call(recording, "/imu", 'SELECT * FROM "/imu" LIMIT 1')
    assert rows[0]["/imu"]["orientation_covariance"][4] == 1.0
    # A whole Image message nests its pixels as a plain list: still capped.
    image = _call(recording, "/camera", 'SELECT * FROM "/camera" LIMIT 1')[0]["/camera"]
    assert image["data"]["truncated"] is True
    assert image["data"]["length"] == WIDTH * HEIGHT


def test_image_data_is_summarized(recording: pathlib.Path) -> None:
    rows = _call(
        recording,
        "/camera",
        'SELECT "/camera".width AS w, "/camera".data AS data FROM "/camera" '
        "ORDER BY timestamp_seconds",
    )
    assert len(rows) == 3
    assert rows[2]["w"] == WIDTH
    data = rows[2]["data"]
    assert data["truncated"] is True
    assert data["length"] == WIDTH * HEIGHT
    assert set(data["head"]) == {2}
    assert WIDTH * HEIGHT > settings.QUERY_MAX_ARRAY_ELEMENTS


def test_numpy_scalars_from_aggregates(recording: pathlib.Path) -> None:
    rows = _call(
        recording,
        "/imu",
        'SELECT list_sum("/imu".orientation_covariance[1:8]) AS s, '
        'len("/imu".points) AS n FROM "/imu" ORDER BY timestamp_seconds',
    )
    assert [row["s"] for row in rows] == [1.0, 2.0, 3.0]
    assert [row["n"] for row in rows] == [2, 2, 2]
