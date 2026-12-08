"""Dry run of the tactile reduce task: what it would keep, without writing anything.

Backs ``preview_pipeline(..., tactile=...)`` for camera sensors. Detection runs
exactly as in the task; calibrations are read from the store but never written (a
sensor without one is calibrated in memory and reported as ``would_create``), and no
log or table is written. The store and the report are shared with the taxel dry run
(``bagel_mcp.tactile.dryrun``).
"""

from __future__ import annotations

from typing import Any

from bagel_mcp.pipeline.tasks.reduce.tactile import ReduceTactile, calibration_store
from bagel_mcp.tactile.dryrun import DryRunCalibrationStore, build_report, clipped_seconds

__all__ = ["DryRunCalibrationStore", "clipped_seconds", "preview_tactile"]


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
    return build_report(
        log,
        [(s.sensor_id, s.sensor_model, s.topic) for s in sensors.values()],
        result.frames.to_pylist(),
        result.events.to_pylist(),
        result,
        store,
        bool(tactile.get("drop_other_topics", False)),
    )
