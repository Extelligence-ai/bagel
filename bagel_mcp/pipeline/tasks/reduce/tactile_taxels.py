"""Keep contact and slip events of taxel tactile sensors, drop idle frames (beta).

For XELA uSkin (``xela_server`` / ``xela_server_ros2`` ``SensStream``) and Contactile
PapillArray (``papillarray_ros_v2`` ``SensorState``) streams in MCAP, ROS 1 ``.bag`` or
ROS 2 ``.db3``, read through the same readers as the camera task. The vendors' custom
message definitions come from the log, so no vendor package is needed, and neither is
OpenCV.

Detection is deterministic: a per-taxel no-contact baseline (median and noise), a
noise-scaled normal-axis threshold with hysteresis, and slip from the rate of change
of shear on the contact taxels. Vendor contact and slip flags are recorded beside
ours, never used in place of them. The reduced log has the input's format, topics,
message types and bytes. ``tactile_taxel_frames``, ``tactile_events`` and
``tactile_calibration`` are written next to it as Parquet, with each unit's baseline
arrays.
"""

from __future__ import annotations

import logging
import pathlib
from typing import Any

import pyarrow.parquet as pq

from bagel_mcp.di import module
from bagel_mcp.pipeline import base, messages
from bagel_mcp.tactile.calibration import CalibrationStore, calibration_store, copy_beside
from bagel_mcp.tactile.config import SensorMapping, TactileConfig
from bagel_mcp.tactile.logs import TactileLog, open_log
from bagel_mcp.tactile.taxel_analyze import (
    TaxelAnalysis,
    TaxelTopic,
    analyze_taxels,
    resolve_taxel_topics,
)


class ReduceTactileTaxels(base.ArtifactMixin, messages.TopicMessageMixin, base.Task):
    """Keep taxel tactile contact and slip events (plus padding), drop idle frames.

    Beta: the tactile modality is in beta, and the taxel thresholds are provisional.

    Natural-language triggers: "keep contact and slip events from the XELA skin",
    "drop idle PapillArray frames", "only keep the grasps in the taxel data".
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
            sensors: Topic -> sensor mapping: ``{topic | topic_regex, sensor_model:
                xela_uskin | papillarray, sensor_id, finger_id?}``. ``sensor_id`` keys
                the stored calibration; for XELA, whose one topic carries every sensor
                on the bus, template it with ``{sensor_pos}`` (``"xela_{sensor_pos}"``).
            pre_seconds: Seconds kept before each event (default: config, 0.2).
            post_seconds: Seconds kept after each event (default: config, 0.2).
            drop_other_topics: Drop non-tactile topics instead of passing them through.
            recalibrate: Compute new calibrations instead of reusing stored ones.
            per_sensor_windows: Keep each sensor's frames only inside its own events
                (default: windows of all sensors are united). A message is kept when
                any sensor in it is kept.
            model_overrides: Threshold overrides per sensor model, same keys as
                ``bagel_mcp/tactile/defaults.yaml``.
            overrides: Threshold overrides per unit, keyed by sensor_id.

        """
        if not sensors:
            raise ValueError("'sensors' must map at least one taxel tactile topic")
        self._mappings = [SensorMapping.model_validate(s) for s in sensors]
        self._config = TactileConfig.load(model_overrides=model_overrides, overrides=overrides)
        for mapping in self._mappings:
            if self._config.kind(mapping.sensor_model) != "taxel":
                raise ValueError(
                    f"sensor_model {mapping.sensor_model!r} is camera-based; use "
                    "bagel_mcp.pipeline.tasks.reduce.tactile for it"
                )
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
    ) -> tuple[TactileLog, dict[str, TaxelTopic], TaxelAnalysis]:
        """Open the log, map its taxel topics and run detection (no output written).

        ``store`` defaults to the calibration store under the artifact directory; the
        dry run passes one that never writes.
        """
        log = open_log(self.factory.build())
        topics = resolve_taxel_topics(sorted(log.topic_types()), self._mappings)
        result = analyze_taxels(
            log,
            topics,
            self._config,
            store or calibration_store(),
            recalibrate=self._recalibrate,
            pre_seconds=self._pre_seconds,
            post_seconds=self._post_seconds,
            per_sensor_windows=self._per_sensor_windows,
        )
        return log, topics, result

    def execute(self, asof_seconds: float, lookback: base.Lookback | None) -> list[pathlib.Path]:
        """Detect events over the whole log and write the reduced log and tables.

        Like the camera task it processes the whole recorded log: run it with
        ``cadence.when: once_at_end`` and no lookback.
        """
        if lookback is not None:
            raise ValueError(
                "The taxel tactile reduce task processes the whole log; remove its lookback "
                "and use cadence when: once_at_end"
            )
        log, topics, result = self.analyze()
        base_path = self.artifact_path(asof_seconds)
        output = log.write_reduced(base_path, topics, result, self._drop_other_topics)
        copies, result.calibration = copy_beside(
            calibration_store(), base_path, result.calibration, result.calibrations
        )
        outputs = [output, *copies]
        for name, table in (
            ("tactile_taxel_frames", result.frames),
            ("tactile_events", result.events),
            ("tactile_calibration", result.calibration),
        ):
            path = base_path.with_name(f"{base_path.name}.{name}.parquet")
            pq.write_table(table, path)
            outputs.append(path)

        logging.info(
            "Reduce tactile taxels: %d event(s) on %d sensor(s); kept %d of %d tactile "
            "messages; wrote %s",
            result.events.num_rows,
            len(result.kept_windows),
            len(result.kept_frames),
            len(result.log_times),
            output,
        )
        return outputs


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = ReduceTactileTaxels
