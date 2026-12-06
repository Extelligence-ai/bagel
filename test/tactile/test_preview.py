"""preview_pipeline(tactile=...): a dry run that reports and writes nothing."""

import pathlib

import pytest

pytest.importorskip("cv2")

from bagel_mcp import server
from bagel_mcp.settings import settings
from test.tactile import synthetic
from test.tactile.test_reduce_tactile_e2e import SENSORS, _run


def _files() -> set[pathlib.Path]:
    root = pathlib.Path(settings.ARTIFACT_DIRECTORY)
    return {p for p in root.rglob("*") if p.is_file()} if root.exists() else set()


def test_tactile_dry_run_reports_per_sensor_and_writes_nothing() -> None:
    before = _files()
    report = server.preview_pipeline(str(synthetic.FIXTURE), tactile={"sensors": SENSORS})
    assert _files() == before, "a dry run must not write calibrations or outputs"
    by_id = {s["sensor_id"]: s for s in report["sensors"]}
    assert set(by_id) == {"DIGIT-D20001", "GS-MINI-2412"}
    for sensor in by_id.values():
        assert sensor["calibration"] == "would_create"
        assert sensor["events"] == {"contact": 1, "slip": 1, "release": 1}
        assert 0 < sensor["frames_kept"] < sensor["frames_total"]
        assert sensor["frames_kept"] + sensor["frames_dropped"] == sensor["frames_total"]
        assert 0 < sensor["idle_fraction"] < 1
    assert report["output_format"] == "mcap"
    assert 0 < report["kept_seconds"] < report["total_seconds"]
    digit = by_id["DIGIT-D20001"]
    assert [e["type"] for e in digit["detected_events"]] == ["contact", "slip", "release"]
    assert digit["event_window_seconds"] > 0
    assert report["written"] == []


def test_dry_run_matches_the_real_run_and_sees_stored_calibrations() -> None:
    produced = _run()  # writes calibrations
    import pyarrow.parquet as pq

    frames = pq.read_table(
        next(p for p in produced if p.name.endswith("tactile_frames.parquet")), partitioning=None
    )
    for lock in pathlib.Path(settings.ARTIFACT_DIRECTORY).rglob("*.lock"):
        lock.unlink()  # left by the real run's save; the dry run must not recreate them
    before = _files()
    report = server.preview_pipeline(str(synthetic.FIXTURE), tactile={"sensors": SENSORS})
    assert _files() == before, "reusing a calibration must not create lock or other files"
    assert all(s["calibration"] == "reused" for s in report["sensors"])
    assert report["frames_total"] == frames.num_rows


def test_classic_preview_still_requires_its_arguments() -> None:
    with pytest.raises(ValueError, match="event_topic, predicate and pre_seconds"):
        server.preview_pipeline(str(synthetic.FIXTURE), event_topic="/robot/status")
    with pytest.raises(ValueError, match="not both"):
        server.preview_pipeline(
            str(synthetic.FIXTURE), event_topic="/x", predicate="true", tactile={"sensors": SENSORS}
        )


def test_kept_seconds_are_clipped_to_the_recording() -> None:
    from bagel_mcp.tactile.preview import clipped_seconds

    second = 1_000_000_000
    # Recording 0-10 s; a window padded to -0.2..1.2 s keeps only 0..1.2 s.
    assert clipped_seconds([(-second // 5, 6 * second // 5)], (0, 10 * second)) == 1.2
    assert clipped_seconds([(9 * second, 11 * second)], (0, 10 * second)) == 1.0
    assert clipped_seconds([(11 * second, 12 * second)], (0, 10 * second)) == 0.0
