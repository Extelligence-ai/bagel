"""preview_pipeline(tactile=...) with taxel sensors: a dry run that reports and writes nothing.

On the committed SYNTHETIC fixtures; needs no OpenCV.
"""

import pathlib

import pyarrow.parquet as pq
import pytest

from bagel_mcp import server
from bagel_mcp.settings import settings
from test.tactile import synthetic_taxels as synth
from test.tactile.test_reduce_tactile_taxels_e2e import PAPILLARRAY_SENSORS, XELA_SENSORS, _run


def _files() -> set[pathlib.Path]:
    root = pathlib.Path(settings.ARTIFACT_DIRECTORY)
    return {p for p in root.rglob("*") if p.is_file()} if root.exists() else set()


def test_taxel_dry_run_reports_per_sensor_and_writes_nothing() -> None:
    before = _files()
    report = server.preview_pipeline(str(synth.XELA_FIXTURE), tactile={"sensors": XELA_SENSORS})
    assert _files() == before, "a dry run must not write calibrations or outputs"
    by_id = {s["sensor_id"]: s for s in report["sensors"]}
    assert set(by_id) == {"XELA-L-1", "XELA-L-2"}  # one per sensor_pos
    for sensor in by_id.values():
        assert sensor["sensor_model"] == "xela_uskin" and sensor["topic"] == "/xServTopic"
        assert sensor["calibration"] == "would_create"
        assert sensor["events"] == {"contact": 1, "slip": 1, "release": 1}
        assert 0 < sensor["frames_kept"] < sensor["frames_total"]
        assert 0 < sensor["idle_fraction"] < 1
        types = [e["type"] for e in sensor["detected_events"]]
        assert types == ["contact", "slip", "release"]
    assert report["output_format"] == "mcap"
    assert 0 < report["kept_seconds"] < report["total_seconds"]
    assert report["written"] == []


def test_taxel_dry_run_matches_the_real_run_and_sees_stored_calibrations() -> None:
    out = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)  # writes calibrations
    frames = pq.read_table(out["tactile_taxel_frames"], partitioning=None)
    events = pq.read_table(out["tactile_events"], partitioning=None).to_pylist()
    for lock in pathlib.Path(settings.ARTIFACT_DIRECTORY).rglob("*.lock"):
        lock.unlink()  # left by the real run's save; the dry run must not recreate them
    before = _files()
    report = server.preview_pipeline(
        str(synth.PAPILLARRAY_ROS2_FIXTURE), tactile={"sensors": PAPILLARRAY_SENSORS}
    )
    assert _files() == before, "reusing a calibration must not create lock or other files"
    (sensor,) = report["sensors"]
    assert sensor["calibration"] == "reused"
    assert report["frames_total"] == frames.num_rows
    assert sum(sensor["events"].values()) == len(events)


def test_mixed_camera_and_taxel_sensors_are_refused() -> None:
    sensors = [*XELA_SENSORS, {"topic": "/d", "sensor_model": "digit", "sensor_id": "d"}]
    with pytest.raises(ValueError, match="one kind"):
        server.preview_pipeline(str(synth.XELA_FIXTURE), tactile={"sensors": sensors})


def test_taxel_dry_run_clips_kept_and_event_seconds_to_the_recording() -> None:
    """Padding that spills past both ends of the log counts only the recorded part."""
    report = server.preview_pipeline(
        str(synth.XELA_FIXTURE),
        tactile={"sensors": XELA_SENSORS, "pre_seconds": 3.0, "post_seconds": 3.0},
    )
    total = report["total_seconds"]
    start = synth.START_NS / 1e9
    # XELA-L-1 touches at about 1.5 s and XELA-L-2 lets go at about 5.5 s of a 6 s log:
    # 3 s of padding covers the whole recording, and no more.
    assert report["kept_seconds"] == total
    by_id = {r["sensor_id"]: r for r in report["sensors"]}
    assert by_id["XELA-L-1"]["event_window_seconds"] == total  # clipped at both ends
    # XELA-L-2's window starts 3 s before its touch (inside the log), ends at the log end.
    touch = by_id["XELA-L-2"]["detected_events"][0]["start_seconds"] - start
    assert by_id["XELA-L-2"]["event_window_seconds"] == pytest.approx(
        total - (touch - 3.0), abs=1e-3
    )


@pytest.mark.parametrize("dir_fd", [True, False])
def test_taxel_dry_run_reads_one_baseline_generation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, dir_fd: bool
) -> None:
    """A save landing between the dry run's file reads must not mix two taxel baselines."""
    import os

    import numpy as np

    from bagel_mcp.tactile import calibration as calibration_module
    from bagel_mcp.tactile.calibration import CalibrationStore, calibrate
    from bagel_mcp.tactile.dryrun import DryRunCalibrationStore

    if not dir_fd:
        monkeypatch.setattr(os, "supports_dir_fd", set())
    store = CalibrationStore(tmp_path)

    def generation(value: float, created: int) -> object:
        cal = calibrate(
            np.full((50, 16, 3), value), sensor_id="XELA-L-1", sensor_model="xela_uskin",
            sensor_kind="taxel", method="median_first_n", n_reference_frames=50,
            sigma_floor=value,
        )  # fmt: skip
        cal.created_at_ns = created
        return cal

    store.save(generation(1.0, 1))
    real_load = np.load
    swapped: list[bool] = []

    def load_and_swap(*args: object, **kwargs: object) -> object:
        array = real_load(*args, **kwargs)
        if not swapped:  # after the first array, another run saves a new baseline
            swapped.append(True)
            store.save(generation(2.0, 2))
        return array

    monkeypatch.setattr(calibration_module.np, "load", load_and_swap)
    dry = DryRunCalibrationStore(tmp_path)
    cal = dry.load("XELA-L-1")
    assert swapped and cal is not None
    assert cal.reference.shape == (16, 3)
    assert cal.created_at_ns == 2  # one generation, the new one
    assert float(cal.reference.mean()) == 2.0 and float(cal.noise_sigma.mean()) == 2.0
    assert dry.reused == {"XELA-L-1"}


def test_taxel_dry_run_with_stalled_stamps_measures_on_log_time(tmp_path: pathlib.Path) -> None:
    """Frozen header stamps: seconds and kept frames come from log time, not one instant."""
    fixture = synth.build_papillarray_ros2(
        tmp_path / "stalled.mcap", stamp=lambda _: synth.START_NS
    )
    report = server.preview_pipeline(str(fixture), tactile={"sensors": PAPILLARRAY_SENSORS})
    assert report["total_seconds"] == pytest.approx(synth.DURATION_S, abs=0.01)
    assert 0 < report["kept_seconds"] < report["total_seconds"] / 2
    assert 0 < report["frames_kept"] < report["frames_total"] / 2
    assert report["clock"] == "log_time"
