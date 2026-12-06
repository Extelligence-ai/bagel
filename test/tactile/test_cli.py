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
