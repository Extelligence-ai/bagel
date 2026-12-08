"""The tactile tables keep their schema through Parquet."""

import pathlib

import pyarrow.parquet as pq

from bagel_mcp.tactile import schema


def test_round_trip_all_tables(tmp_path: pathlib.Path) -> None:
    frames = schema.table(
        [
            {
                "timestamp_ns": 1, "sensor_id": "D1", "sensor_model": "digit", "finger_id": None,
                "source_topic": "/digit", "frame_index": 0, "width": 320, "height": 240,
                "encoding": "rgb8", "contact_score": 0.5, "contact_state": True,
                "contact_area_px": 10, "centroid_x": 1.5, "centroid_y": None,
                "flow_mag_mean": None, "shear_x": None, "shear_y": None, "slip_flag": False,
                "event_id": None,
            }
        ],
        schema.TACTILE_FRAMES,
    )  # fmt: skip
    events = schema.table(
        [
            {
                "event_id": 0, "sensor_id": "D1", "sensor_kind": "vision", "event_type": "release",
                "t_start_ns": 1, "t_end_ns": 2, "peak_contact_area_px": None, "peak_flow_mag": None,
                "n_frames": 0,
            }
        ],
        schema.TACTILE_EVENTS,
    )  # fmt: skip
    calibration = schema.table(
        [
            {
                "sensor_id": "X1", "sensor_model": "taxel_model", "sensor_kind": "taxel",
                "created_at_ns": 5, "n_reference_frames": 30, "reference_frame_path": None,
                "reference_array_path": "r.npy", "noise_sigma_path": "s.npy",
                "global_noise_sigma": 0.1, "method": "median_first_n",
            }
        ],
        schema.TACTILE_CALIBRATION,
    )  # fmt: skip
    for name, table, expected in (
        ("frames", frames, schema.TACTILE_FRAMES),
        ("events", events, schema.TACTILE_EVENTS),
        ("calibration", calibration, schema.TACTILE_CALIBRATION),
    ):
        path = tmp_path / f"{name}.parquet"
        pq.write_table(table, path)
        back = pq.read_table(path)
        assert back.schema.equals(expected), name
        assert back.to_pylist() == table.to_pylist()


def test_frames_table_is_vision_only_and_shared_tables_carry_sensor_kind() -> None:
    assert "sensor_kind" not in schema.TACTILE_FRAMES.names
    assert "sensor_kind" in schema.TACTILE_EVENTS.names
    assert "sensor_kind" in schema.TACTILE_CALIBRATION.names
    assert schema.TACTILE_CALIBRATION.field("reference_frame_path").nullable
    assert schema.TACTILE_EVENTS.field("peak_contact_area_px").nullable  # null for taxel
