"""Dry run of the taxel reduce task (XELA, PapillArray): what it would keep, writing nothing.

Backs ``preview_pipeline(..., tactile=...)`` when the sensors are taxel models. Same
contract and report as the camera dry run (``bagel_mcp.tactile.dryrun``); needs no
OpenCV.
"""

from __future__ import annotations

from typing import Any

from bagel_mcp.pipeline.tasks.reduce.tactile_taxels import ReduceTactileTaxels
from bagel_mcp.tactile.calibration import calibration_store
from bagel_mcp.tactile.dryrun import DryRunCalibrationStore, build_report


def preview_taxels(
    path: str, tactile: dict[str, Any], source_args: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Report per sensor what the taxel reduce task would keep and drop.

    Args:
        path: The recorded log.
        tactile: The ``bagel_mcp.pipeline.tasks.reduce.tactile_taxels`` task arguments
            (``sensors`` plus any of its optional arguments).
        source_args: Source options, as for ``preview_pipeline``'s ``args``.

    """
    task = ReduceTactileTaxels(**tactile)
    task.setup(path=path, **(source_args or {}))
    store = DryRunCalibrationStore(calibration_store().root)
    log, _topics, result = task.analyze(store)
    frames = result.frames.to_pylist()
    sensors = {
        f["sensor_id"]: (f["sensor_id"], f["sensor_model"], f["source_topic"]) for f in frames
    }
    return build_report(
        log,
        list(sensors.values()),
        frames,
        result.events.to_pylist(),
        result,
        store,
        bool(tactile.get("drop_other_topics", False)),
    )
