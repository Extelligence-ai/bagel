"""Arrow schemas of the tactile tables.

``tactile_frames`` is vision-only (one row per camera frame; image bytes are not
stored, a row points back at its message by ``source_topic`` + ``frame_index`` /
``timestamp_ns``). ``tactile_events`` and ``tactile_calibration`` are shared by every
sensor kind and carry ``sensor_kind`` so taxel sensors can be added later with their
own frames table.
"""

from __future__ import annotations

import pyarrow as pa

TACTILE_FRAMES = pa.schema(
    [
        pa.field("timestamp_ns", pa.int64(), nullable=False),
        pa.field("sensor_id", pa.string(), nullable=False),
        pa.field("sensor_model", pa.string(), nullable=False),
        pa.field("finger_id", pa.string()),
        pa.field("source_topic", pa.string(), nullable=False),
        pa.field("frame_index", pa.int64(), nullable=False),
        pa.field("width", pa.int32(), nullable=False),
        pa.field("height", pa.int32(), nullable=False),
        pa.field("encoding", pa.string(), nullable=False),
        pa.field("contact_score", pa.float32(), nullable=False),
        pa.field("contact_state", pa.bool_(), nullable=False),
        pa.field("contact_area_px", pa.int32(), nullable=False),
        pa.field("centroid_x", pa.float32()),
        pa.field("centroid_y", pa.float32()),
        pa.field("flow_mag_mean", pa.float32()),
        pa.field("shear_x", pa.float32()),
        pa.field("shear_y", pa.float32()),
        pa.field("slip_flag", pa.bool_(), nullable=False),
        pa.field("event_id", pa.int64()),
    ]
)

TACTILE_EVENTS = pa.schema(
    [
        pa.field("event_id", pa.int64(), nullable=False),
        pa.field("sensor_id", pa.string(), nullable=False),
        pa.field("sensor_kind", pa.string(), nullable=False),
        pa.field("event_type", pa.string(), nullable=False),  # contact | slip | release
        pa.field("t_start_ns", pa.int64(), nullable=False),
        pa.field("t_end_ns", pa.int64(), nullable=False),
        # Pixels, so vision only; null for sensors without an image (taxel).
        pa.field("peak_contact_area_px", pa.int32()),
        pa.field("peak_flow_mag", pa.float32()),
        pa.field("n_frames", pa.int32(), nullable=False),
    ]
)

TACTILE_CALIBRATION = pa.schema(
    [
        pa.field("sensor_id", pa.string(), nullable=False),
        pa.field("sensor_model", pa.string(), nullable=False),
        pa.field("sensor_kind", pa.string(), nullable=False),
        pa.field("created_at_ns", pa.int64(), nullable=False),
        pa.field("n_reference_frames", pa.int32(), nullable=False),
        # PNG of the reference image; null for sensors without an image (taxel).
        pa.field("reference_frame_path", pa.string()),
        # Lossless baseline array (.npy), any shape: H x W for vision, per taxel later.
        pa.field("reference_array_path", pa.string(), nullable=False),
        pa.field("noise_sigma_path", pa.string(), nullable=False),
        pa.field("global_noise_sigma", pa.float32(), nullable=False),
        pa.field("method", pa.string(), nullable=False),
    ]
)


def table(rows: list[dict], schema: pa.Schema) -> pa.Table:
    """Build a table from row dicts, enforcing the schema (missing nullable keys -> null)."""
    columns = {field.name: [row.get(field.name) for row in rows] for field in schema}
    return pa.Table.from_pydict(columns, schema=schema)
