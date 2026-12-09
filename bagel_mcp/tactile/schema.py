"""Arrow schemas of the tactile tables.

``tactile_frames`` is vision-only (one row per camera frame; image bytes are not
stored, a row points back at its message by ``source_topic`` + ``frame_index`` /
``timestamp_ns``). ``tactile_taxel_frames`` is its taxel (XELA, PapillArray)
counterpart: one row per sensor per message, per-taxel values stay in the source log.
``tactile_events`` and ``tactile_calibration`` are shared by every sensor kind and
carry ``sensor_kind``.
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
        # Moved-pixel fraction against the previous frame (time_local baseline only).
        pa.field("motion_score", pa.float32()),
        pa.field("event_id", pa.int64()),
    ]
)

# One row per taxel sensor per message. Raw per-taxel values are not copied: a row
# points back at its message by source_topic + frame_index (the message's 0-based
# position on its topic; one XELA message holds several sensors, told apart by
# sensor_id). Normal and shear are baseline-subtracted, in the signal's own units
# (raw counts for XELA taxels, N for PapillArray force). vendor_* columns hold what
# the sensor itself reported, next to ours and never replacing them; null when the
# sensor reports nothing.
TACTILE_TAXEL_FRAMES = pa.schema(
    [
        pa.field("timestamp_ns", pa.int64(), nullable=False),
        pa.field("sensor_id", pa.string(), nullable=False),
        pa.field("sensor_model", pa.string(), nullable=False),
        pa.field("finger_id", pa.string()),
        pa.field("source_topic", pa.string(), nullable=False),
        pa.field("frame_index", pa.int64(), nullable=False),
        pa.field("n_taxels", pa.int32(), nullable=False),
        pa.field("normal_force_sum", pa.float32(), nullable=False),
        pa.field("normal_force_max", pa.float32(), nullable=False),
        pa.field("shear_x_mean", pa.float32()),  # over contact taxels; null without any
        pa.field("shear_y_mean", pa.float32()),
        pa.field("shear_rate", pa.float32()),  # units/s over slip.window_frames
        pa.field("contact_score", pa.float32(), nullable=False),
        pa.field("contact_state", pa.bool_(), nullable=False),
        pa.field("contact_taxels", pa.int32(), nullable=False),
        pa.field("slip_flag", pa.bool_(), nullable=False),
        pa.field("event_id", pa.int64()),
        pa.field("vendor_contact", pa.bool_()),  # PapillArray is_contact
        pa.field("vendor_contact_taxels", pa.int32()),  # PapillArray pillars in_contact
        pa.field("vendor_slip", pa.bool_()),  # PapillArray: any pillar SLIPPED (3)
        pa.field("vendor_slip_state_max", pa.int32()),  # PapillArray max slip_state
        pa.field("vendor_time_ns", pa.int64()),  # XELA SensorFull.time, PapillArray tus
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
        # Taxel events only (null for vision): peak active taxels, peak shear rate.
        pa.field("peak_contact_taxels", pa.int32()),
        pa.field("peak_shear_rate", pa.float32()),
        # What t_start_ns / t_end_ns are on: "header" (the frames' timestamp_ns) or
        # "log_time" (MCAP log time; the run's header stamps stalled).
        pa.field("clock", pa.string()),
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
        # The clock the run that used this calibration detected on (see tactile_events).
        pa.field("clock", pa.string()),
    ]
)


def table(rows: list[dict], schema: pa.Schema) -> pa.Table:
    """Build a table from row dicts, enforcing the schema (missing nullable keys -> null)."""
    columns = {field.name: [row.get(field.name) for row in rows] for field in schema}
    return pa.Table.from_pydict(columns, schema=schema)
