"""Shared pieces of the tactile dry runs (camera and taxel), without OpenCV.

Backs ``preview_pipeline(..., tactile=...)``: a store that reads but never writes,
and the per-sensor report both dry runs return. Detection runs exactly as in the
tasks; a sensor without a stored calibration is calibrated in memory and reported
as ``would_create``; no log, table or calibration is written.
"""

from __future__ import annotations

from typing import Any, Literal

from bagel_mcp.tactile.calibration import Calibration, CalibrationStore
from bagel_mcp.tactile.config import TactileConfig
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


def _time(frame: dict, result: Any) -> int:  # noqa: ANN401 -- either analysis
    """Return a frame's time on the clock the analysis kept windows on."""
    if getattr(result, "clock", "header") == "log_time":
        return result.log_times[(frame["source_topic"], frame["frame_index"])]
    return frame["timestamp_ns"]


def output_format(log: object) -> str:
    """Name the format the reduced log would be written in."""
    if isinstance(log, McapLog):
        return "mcap"
    if isinstance(log, BagLog):
        return "ros1_bag" if log.ros_version == 1 else "ros2_bag"
    return "unknown"


def request_kind(tactile: dict[str, Any]) -> Literal["vision", "taxel"]:
    """Say which dry run a ``tactile`` argument set is for, from its sensor models.

    Camera (``digit``, ``gelsight_mini``) and taxel (``xela_uskin``, ``papillarray``)
    sensors run as separate tasks, so one request maps one kind.
    """
    config = TactileConfig.load(model_overrides=tactile.get("model_overrides"))
    kinds = {config.kind(s["sensor_model"]) for s in tactile.get("sensors") or []}
    if len(kinds) != 1:
        raise ValueError(
            "`tactile` must map sensors of one kind: camera models (reduce.tactile) or "
            f"taxel models (reduce.tactile_taxels), not {sorted(kinds) or 'none'}"
        )
    return kinds.pop()  # type: ignore[return-value]


def build_report(  # noqa: PLR0913
    log: object,
    sensors: list[tuple[str, str, str]],
    frames: list[dict],
    events: list[dict],
    result: Any,  # noqa: ANN401 -- TactileAnalysis or TaxelAnalysis
    store: DryRunCalibrationStore,
    drop_other_topics: bool,
) -> dict[str, Any]:
    """Per-sensor report of what a reduce run would keep and drop.

    Args:
        log: The opened log.
        sensors: (sensor_id, sensor_model, topic) per sensor.
        frames: Frame-table rows (camera or taxel; both carry the keys used here).
        events: ``tactile_events`` rows.
        result: The analysis (``kept_frames``, ``kept_windows``).
        store: The dry-run store that saw the calibration lookups.
        drop_other_topics: The task's flag, echoed.

    """
    report = []
    for sensor_id, sensor_model, topic in sorted(sensors):
        mine = [f for f in frames if f["sensor_id"] == sensor_id]
        kept = sum((f["source_topic"], f["frame_index"]) in result.kept_frames for f in mine)
        in_contact = sum(f["contact_state"] for f in mine)
        counts = {"contact": 0, "slip": 0, "release": 0}
        detected = []
        for event in events:
            if event["sensor_id"] == sensor_id:
                counts[event["event_type"]] += 1
                detected.append(
                    {
                        "type": event["event_type"],
                        "start_seconds": event["t_start_ns"] / SECOND_NS,
                        "end_seconds": event["t_end_ns"] / SECOND_NS,
                    }
                )
        windows = result.kept_windows.get(sensor_id, [])
        own = [_time(f, result) for f in mine]
        sensor_bounds = (min(own), max(own)) if own else (0, 0)
        total = len(mine)
        report.append(
            {
                "sensor_id": sensor_id,
                "sensor_model": sensor_model,
                "topic": topic,
                "frames_total": total,
                "frames_kept": kept,
                "frames_dropped": total - kept,
                "kept_fraction": round(kept / total, 4) if total else 0.0,
                "idle_fraction": round(1 - in_contact / total, 4) if total else 0.0,
                "events": counts,
                "detected_events": detected,
                "event_window_seconds": round(clipped_seconds(windows, sensor_bounds), 3),
                "calibration": "reused" if sensor_id in store.reused else "would_create",
            }
        )
    total = sum(r["frames_total"] for r in report)
    kept = sum(r["frames_kept"] for r in report)
    stamps = [_time(f, result) for f in frames]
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
        "output_format": output_format(log),
        "drop_other_topics": drop_other_topics,
        "written": [],
    }
