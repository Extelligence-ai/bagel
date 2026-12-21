"""Every tool that takes a source path reports a missing path the same plain way."""

import asyncio
import pathlib
from typing import Any

import pytest

from bagel_mcp import server


@pytest.mark.parametrize(
    ("tool", "kwargs"),
    [
        ("describe_data_source", {}),
        ("describe_topic", {"topic": "/odom"}),
        ("read_loggings", {}),
        ("query_messages", {"sql_statement": "SELECT 1", "topic": "/odom"}),
        ("preview_pipeline", {"event_topic": "/odom", "predicate": "true", "pre_seconds": 1.0}),
        ("preview_anomalies", {"window_seconds": 1.0}),
        ("export_for_plotjuggler", {"topics": ["/imu"], "start_seconds": 0.0, "end_seconds": 1.0}),
        ("export_for_rerun", {"topics": ["/imu"], "start_seconds": 0.0, "end_seconds": 1.0}),
        ("export_for_lichtblick", {"topics": ["/imu"], "start_seconds": 0.0, "end_seconds": 1.0}),
    ],
)
def test_tools_report_missing_path(
    tool: str, kwargs: dict[str, Any], tmp_path: pathlib.Path
) -> None:
    # GIVEN
    missing = str(tmp_path / "nope" / "bag.mcap")
    fn = getattr(server, tool)
    fn = getattr(fn, "fn", fn)

    # WHEN
    with pytest.raises(ValueError, match="path not found") as exc:
        result = fn(missing, **kwargs)
        if asyncio.iscoroutine(result):
            asyncio.run(result)

    # THEN
    assert missing in str(exc.value)
