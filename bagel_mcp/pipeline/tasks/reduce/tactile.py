"""Keep contact and slip events of vision-based tactile sensors, drop idle frames.

For GelSight Mini and DIGIT ``sensor_msgs/Image`` / ``CompressedImage`` streams in
MCAP (ROS 1 or ROS 2 encoded), ROS 1 ``.bag`` or ROS 2 ``.db3`` bags, read through
Bagel's existing readers. Detection is deterministic: a per-unit no-contact
reference, a noise-scaled difference threshold with hysteresis, and Farneback
optical flow for slip. The reduced log has the input's format, topics, message types
and message bytes (raw copy), so it opens unchanged in Foxglove, Rerun or
PlotJuggler. ``tactile_frames``, ``tactile_events`` and ``tactile_calibration`` are
written next to it as Parquet, with each unit's reference image and arrays.
"""

from __future__ import annotations

import logging
import pathlib
from collections.abc import Iterator
from typing import Any

import numpy as np
import pyarrow.parquet as pq

try:
    import cv2  # fail at import with the right install hint
except ModuleNotFoundError as error:  # name=None: keep di.module's generic `cv` hint out
    raise ModuleNotFoundError(
        "bagel_mcp.pipeline.tasks.reduce.tactile needs OpenCV. Install it with: pip install "
        "'bagel-mcp[tactile]' (uv sync --extra tactile in a checkout), or use the "
        "ros2-jazzy-tactile Docker image."
    ) from error

from bagel_mcp.di import module
from bagel_mcp.pipeline import base, mcap_raw, messages
from bagel_mcp.settings import settings
from bagel_mcp.tactile import schema
from bagel_mcp.tactile.analyze import TactileAnalysis, analyze
from bagel_mcp.tactile.calibration import CalibrationStore
from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics
from bagel_mcp.tactile.logs import McapLog, TactileLog, open_log

CALIBRATION_DIRNAME = "tactile_calibration"


class ReduceTactile(base.ArtifactMixin, messages.TopicMessageMixin, base.Task):
    """Keep tactile contact and slip events (plus padding) and drop idle tactile frames.

    Natural-language triggers: "keep contact and slip events, drop idle frames",
    "only keep the frames where the gel is touched", "strip idle tactile frames".
    """

    needs_recorded_log = True

    def __init__(  # noqa: PLR0913
        self,
        sensors: list[dict[str, Any]],
        pre_seconds: float | None = None,
        post_seconds: float | None = None,
        drop_other_topics: bool = False,
        recalibrate: bool = False,
        per_sensor_windows: bool = False,
        model_overrides: dict[str, dict[str, Any]] | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Initialize the task.

        Args:
            sensors: Topic -> sensor mapping, one entry per tactile camera:
                ``{topic | topic_regex, sensor_model: digit | gelsight_mini, sensor_id,
                finger_id?}``. ``sensor_id`` (the unit serial when known) keys the
                stored calibration.
            pre_seconds: Seconds kept before each event (default: config, 0.2).
            post_seconds: Seconds kept after each event (default: config, 0.2).
            drop_other_topics: Drop non-tactile topics instead of passing them through.
            recalibrate: Compute new calibrations instead of reusing stored ones.
            per_sensor_windows: Keep each sensor's frames only inside its own events
                (default: windows of all sensors are united).
            model_overrides: Threshold overrides per sensor model, same keys as
                ``bagel_mcp/tactile/defaults.yaml`` (e.g. ``{digit: {slip: {slip_thresh: 0.8}}}``).
            overrides: Threshold overrides per unit, keyed by sensor_id.

        """
        if not sensors:
            raise ValueError("'sensors' must map at least one tactile topic")
        self._mappings = [SensorMapping.model_validate(s) for s in sensors]
        self._config = TactileConfig.load(model_overrides=model_overrides, overrides=overrides)
        for mapping in self._mappings:
            self._config.model(mapping.sensor_model)
        for value in (pre_seconds, post_seconds):
            if value is not None and value < 0:
                raise ValueError("'pre_seconds' and 'post_seconds' must be non-negative")
        self._pre_seconds = pre_seconds
        self._post_seconds = post_seconds
        self._drop_other_topics = drop_other_topics
        self._recalibrate = recalibrate
        self._per_sensor_windows = per_sensor_windows

    def analyze(
        self, store: CalibrationStore | None = None
    ) -> tuple[TactileLog, dict, TactileAnalysis]:
        """Open the log, map its tactile topics and run detection (no output written).

        ``store`` defaults to the calibration store under the artifact directory; the
        dry run passes one that never writes.
        """
        log = open_log(self.factory.build())
        sensors = resolve_topics(sorted(log.image_topics()), self._mappings)
        self._config.check_overrides([s.sensor_id for s in sensors.values()])
        result = analyze(
            log,
            sensors,
            self._config,
            store or calibration_store(),
            recalibrate=self._recalibrate,
            pre_seconds=self._pre_seconds,
            post_seconds=self._post_seconds,
            per_sensor_windows=self._per_sensor_windows,
        )
        return log, sensors, result

    def execute(self, asof_seconds: float, lookback: base.Lookback | None) -> list[pathlib.Path]:
        """Detect events over the whole log and write the reduced log and tables.

        The task always processes the whole recorded log, so run it with
        ``cadence.when: once_at_end`` and no lookback.
        """
        if lookback is not None:
            raise ValueError(
                "The tactile reduce task processes the whole log; remove its lookback and "
                "use cadence when: once_at_end"
            )
        log, sensors, result = self.analyze()
        base_path = self.artifact_path(asof_seconds)
        output = log.write_reduced(base_path, sensors, result, self._drop_other_topics)
        outputs = [output, *self._calibration_copies(base_path, result)]
        for name, table in (
            ("tactile_frames", result.frames),
            ("tactile_events", result.events),
            ("tactile_calibration", result.calibration),
        ):
            path = base_path.with_name(f"{base_path.name}.{name}.parquet")
            pq.write_table(table, path)
            outputs.append(path)

        logging.info(
            "Reduce tactile: %d event(s) on %d sensor(s); kept %d of %d tactile frames; wrote %s",
            result.events.num_rows,
            len(sensors),
            len(result.kept_frames),
            result.frames.num_rows,
            output,
        )
        return outputs

    @staticmethod
    def _calibration_copies(base_path: pathlib.Path, result: TactileAnalysis) -> list[pathlib.Path]:
        """Write each unit's reference files next to the output; point the table at them.

        Written from the calibration this analysis detected against (held in memory),
        never copied from the store: another run sharing the sensor_id may replace the
        stored calibration in the meantime. The canonical calibration stays in the
        store for reuse; the table's paths are file names relative to the output.
        """
        store = calibration_store()
        written: list[pathlib.Path] = []
        rows = result.calibration.to_pylist()
        for row in rows:
            calibration = result.calibrations[row["sensor_id"]]
            prefix = f"{base_path.name}.{store.directory(row['sensor_id']).name}"
            arrays = {
                "reference_array_path": ("reference.npy", calibration.reference),
                "noise_sigma_path": ("noise_sigma.npy", calibration.noise_sigma),
            }
            for column, (suffix, array) in arrays.items():
                target = base_path.with_name(f"{prefix}.{suffix}")
                np.save(target, array)
                written.append(target)
                row[column] = target.name
            if row["reference_frame_path"]:
                target = base_path.with_name(f"{prefix}.reference.png")
                cv2.imwrite(str(target), np.clip(calibration.reference, 0, 255).astype(np.uint8))
                written.append(target)
                row["reference_frame_path"] = target.name
        result.calibration = schema.table(rows, schema.TACTILE_CALIBRATION)
        return written


def calibration_store() -> CalibrationStore:
    """Where calibrations are stored by sensor_id (under the artifact directory)."""
    return CalibrationStore(pathlib.Path(settings.ARTIFACT_DIRECTORY) / CALIBRATION_DIRNAME)


def kept_records(
    log: McapLog, sensors: dict, result: TactileAnalysis, drop_other_topics: bool = False
) -> Iterator[mcap_raw.RawRecord]:
    """Yield the raw records of a reduced MCAP log (see ``McapLog.records``)."""
    return log.records(sensors, result, drop_other_topics)


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = ReduceTactile
