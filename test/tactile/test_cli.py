"""python -m bagel_mcp.tactile topics|preview, as the walkthrough uses them."""

import pathlib

import pytest
import yaml

pytest.importorskip("cv2")

from bagel_mcp.tactile import __main__ as cli
from test.tactile import synthetic
from test.tactile.test_reduce_tactile_e2e import SENSORS


def test_topics_reads_everything_from_the_data() -> None:
    rows = {r["topic"]: r for r in cli.topics(str(synthetic.FIXTURE))}
    assert set(rows) == {"/digit/image_raw", "/gelsight/image/compressed"}
    digit = rows["/digit/image_raw"]
    assert (digit["frames"], digit["width"], digit["height"]) == (210, 48, 36)
    assert (digit["encoding"], digit["rate_hz"]) == ("rgb8", 30.0)
    assert rows["/gelsight/image/compressed"]["encoding"] == "jpeg"


def test_preview_reads_the_task_from_a_pipeline_file(tmp_path: pathlib.Path) -> None:
    pipeline = tmp_path / "p.yaml"
    pipeline.write_text(
        yaml.safe_dump(
            {
                "name": "t",
                "site": "s",
                "asset": "a",
                "path": str(synthetic.FIXTURE),
                "allow_failure": False,
                "cadence": {"topic": "/robot/status", "when": "once_at_end"},
                "tasks": [{"module": cli.TASK, "args": {"sensors": SENSORS}}],
            }
        )
    )
    report = cli.preview(str(pipeline))
    assert report["frames_total"] == 385
    assert report["written"] == []


def test_an_unsupported_camera_does_not_block_topic_discovery(tmp_path: pathlib.Path) -> None:
    """A 32FC1 depth image next to the gel must be reported, not abort the listing."""
    import numpy as np
    from mcap_ros2.writer import Writer

    from bagel_mcp.pipeline import mcap_raw
    from bagel_mcp.tactile import images

    log = tmp_path / "with_depth.mcap"
    mcap_raw.write_raw_messages(log, mcap_raw.iter_raw_messages([synthetic.FIXTURE]))
    depth = tmp_path / "depth.mcap"
    with open(depth, "wb") as stream:
        writer = Writer(stream)
        schema = writer.register_msgdef("sensor_msgs/msg/Image", images.ROS2_IMAGE_MSGDEF)
        for i in range(3):
            ts = synthetic.START_NS + i * 100_000_000
            writer.write_message(
                "/camera/depth",
                schema,
                {
                    "header": images.ros2_header(ts, "depth"),
                    "height": 4,
                    "width": 4,
                    "encoding": "32FC1",
                    "is_bigendian": 0,
                    "step": 16,
                    "data": np.zeros(16, np.float32).tobytes(),
                },
                log_time=ts,
                publish_time=ts,
            )
        writer.finish()
    directory = tmp_path / "log"
    directory.mkdir()
    log.rename(directory / "a.mcap")
    depth.rename(directory / "b.mcap")

    rows = {r["topic"]: r for r in cli.topics(str(directory))}
    assert rows["/camera/depth"]["supported"] is False
    assert "32FC1" in rows["/camera/depth"]["reason"]
    assert rows["/camera/depth"]["frames"] == 3
    assert rows["/digit/image_raw"]["supported"] is True
    assert rows["/digit/image_raw"]["width"] == 48
