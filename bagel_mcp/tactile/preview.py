"""Dry run of the tactile reduce task: what it would keep, without writing anything.

Backs ``preview_pipeline(..., tactile=...)``. Detection runs exactly as in the task;
calibrations are read from the store but never written (a sensor without one is
calibrated in memory and reported as ``would_create``), and no log or table is written.
"""

from __future__ import annotations

from typing import Any

from bagel_mcp.pipeline.tasks.reduce.tactile import ReduceTactile, calibration_store
from bagel_mcp.tactile.calibration import Calibration, CalibrationStore
from bagel_mcp.tactile.events import merge_windows
from bagel_mcp.tactile.logs import BagLog, McapLog

SECOND_NS = 1_000_000_000


class DryRunCalibrationStore(CalibrationStore):
    """Reads stored calibrations; records instead of writing."""

    def __init__(self, root: object) -> None:
        """Wrap the real store's directory."""
        super().__init__(root)
        self.reused: set[str] = set()
        self.created: set[str] = set()

    def load(self, sensor_id: str) -> Calibration | None:
        """Return the stored calibration, noting that it would be reused."""
        calibration = self.read(sensor_id)  # no lock: a dry run creates no files
        if calibration is not None:
            self.reused.add(sensor_id)
        return calibration

    def save(self, calibration: Calibration) -> Calibration:
        """Do not write; note that this sensor would get a new calibration."""
        self.created.add(calibration.sensor_id)
        self.reused.discard(calibration.sensor_id)
        return calibration


def clipped_seconds(windows: list[tuple[int, int]], bounds: tuple[int, int]) -> float:
    """Seconds covered by merged ``windows`` (ns) inside the recording ``bounds`` (ns).

    Padded windows can extend before the first or after the last frame; only the part
    inside the recording is kept data.
    """
    lo, hi = bounds
    return sum(max(0, min(b, hi) - max(a, lo)) for a, b in windows) / SECOND_NS


def _output_format(log: object) -> str:
    if isinstance(log, McapLog):
        return "mcap"
    if isinstance(log, BagLog):
        return "ros1_bag" if log.ros_version == 1 else "ros2_bag"
    return "unknown"


def preview_tactile(
    path: str, tactile: dict[str, Any], source_args: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Report per sensor what the tactile reduce task would keep and drop.

    Args:
        path: The recorded log.
        tactile: The ``bagel_mcp.pipeline.tasks.reduce.tactile`` task arguments
            (``sensors`` plus any of its optional arguments).
        source_args: Source options, as for ``preview_pipeline``'s ``args``.

    """
    task = ReduceTactile(**tactile)
    task.setup(path=path, **(source_args or {}))
    store = DryRunCalibrationStore(calibration_store().root)
    log, sensors, result = task.analyze(store)

    frames = result.frames.to_pylist()
    events = result.events.to_pylist()
    report = []
    for sensor in sorted(sensors.values(), key=lambda s: s.sensor_id):
        mine = [f for f in frames if f["sensor_id"] == sensor.sensor_id]
        kept = sum((f["source_topic"], f["frame_index"]) in result.kept_frames for f in mine)
        in_contact = sum(f["contact_state"] for f in mine)
        counts = {"contact": 0, "slip": 0, "release": 0}
        detected = []
        for event in events:
            if event["sensor_id"] == sensor.sensor_id:
                counts[event["event_type"]] += 1
                detected.append(
                    {
                        "type": event["event_type"],
                        "start_seconds": event["t_start_ns"] / SECOND_NS,
                        "end_seconds": event["t_end_ns"] / SECOND_NS,
                    }
                )
        windows = result.kept_windows.get(sensor.sensor_id, [])
        own = [f["timestamp_ns"] for f in mine]
        sensor_bounds = (min(own), max(own)) if own else (0, 0)
        total = len(mine)
        report.append(
            {
                "sensor_id": sensor.sensor_id,
                "sensor_model": sensor.sensor_model,
                "topic": sensor.topic,
                "frames_total": total,
                "frames_kept": kept,
                "frames_dropped": total - kept,
                "kept_fraction": round(kept / total, 4) if total else 0.0,
                "idle_fraction": round(1 - in_contact / total, 4) if total else 0.0,
                "events": counts,
                "detected_events": detected,
                "event_window_seconds": round(clipped_seconds(windows, sensor_bounds), 3),
                "calibration": "reused" if sensor.sensor_id in store.reused else "would_create",
            }
        )
    total = sum(r["frames_total"] for r in report)
    kept = sum(r["frames_kept"] for r in report)
    stamps = [f["timestamp_ns"] for f in frames]
    bounds = (min(stamps), max(stamps)) if stamps else (0, 0)
    span = (bounds[1] - bounds[0]) / SECOND_NS
    kept_seconds = clipped_seconds(merge_windows(*result.kept_windows.values()), bounds)
    return {
        "kept_seconds": round(kept_seconds, 3),
        "total_seconds": round(span, 3),
        "sensors": report,
        "frames_total": total,
        "frames_kept": kept,
        "kept_fraction": round(kept / total, 4) if total else 0.0,
        "output_format": _output_format(log),
        "drop_other_topics": bool(tactile.get("drop_other_topics", False)),
        "written": [],
    }
