"""Keep contact and slip events of vision-based tactile sensors, drop idle frames.

For GelSight Mini and DIGIT image streams in MCAP (ROS 1 or ROS 2 encoded
``sensor_msgs/Image`` / ``CompressedImage``). Detection is deterministic: a per-unit
no-contact reference, a noise-scaled difference threshold with hysteresis, and
Farneback optical flow for slip. The reduced MCAP keeps the same topics, schemas and
message bytes as the input (raw record passthrough), so it opens unchanged in
Foxglove, Rerun or PlotJuggler. ``tactile_frames``, ``tactile_events`` and
``tactile_calibration`` are written next to it as Parquet.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
from collections.abc import Iterator
from typing import Any

import pyarrow.parquet as pq

try:
    import cv2  # noqa: F401 -- fail at import with the right install hint
except ModuleNotFoundError as error:  # name=None: keep di.module's generic `cv` hint out
    raise ModuleNotFoundError(
        "bagel_mcp.pipeline.tasks.reduce.tactile needs OpenCV. Install it with: pip install "
        "'bagel-mcp[tactile]' (uv sync --extra tactile in a checkout), or use the "
        "ros2-jazzy-tactile Docker image."
    ) from error

from bagel_mcp.di import module
from bagel_mcp.pipeline import base, mcap_raw, messages
from bagel_mcp.settings import settings
from bagel_mcp.tactile.analyze import TactileAnalysis, analyze
from bagel_mcp.tactile.calibration import CalibrationStore
from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics
from bagel_mcp.tactile.images import image_topics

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

    def execute(self, asof_seconds: float, lookback: base.Lookback | None) -> list[pathlib.Path]:
        """Detect events over the whole log and write the reduced MCAP and tables."""
        data_source = self.factory.build()
        mcap_files = getattr(data_source, "mcap_files", None)
        if mcap_files is None:
            raise ValueError(
                "The tactile reduce task reads MCAP logs (ROS 1 or ROS 2 encoded); "
                "convert .bag / .db3 recordings to MCAP first"
            )
        sensors = resolve_topics(sorted(image_topics(mcap_files)), self._mappings)
        if not sensors:
            raise ValueError("No image topic in this log matches the 'sensors' mapping")
        store = CalibrationStore(pathlib.Path(settings.ARTIFACT_DIRECTORY) / CALIBRATION_DIRNAME)
        result = analyze(
            mcap_files,
            sensors,
            self._config,
            store,
            recalibrate=self._recalibrate,
            pre_seconds=self._pre_seconds,
            post_seconds=self._post_seconds,
            per_sensor_windows=self._per_sensor_windows,
        )

        output_file = self.artifact_path(asof_seconds, ".mcap")
        written = mcap_raw.write_raw_messages(
            output_file, kept_records(mcap_files, sensors, result, self._drop_other_topics)
        )
        outputs = [output_file]
        for name, table in (
            ("tactile_frames", result.frames),
            ("tactile_events", result.events),
            ("tactile_calibration", result.calibration),
        ):
            path = output_file.with_name(f"{output_file.stem}.{name}.parquet")
            pq.write_table(table, path)
            outputs.append(path)

        total = result.frames.num_rows
        logging.info(
            "Reduce tactile: %d event(s) on %d sensor(s); kept %d of %d tactile frames; "
            "wrote %d messages to %s",
            result.events.num_rows,
            len(sensors),
            len(result.kept_frames),
            total,
            written,
            output_file,
        )
        return outputs


def _with_global_ids(mcap_files: list[pathlib.Path]) -> Iterator[mcap_raw.RawRecord]:
    """Raw records of every file, with schema and channel ids unique across files.

    MCAP ids are file-local, and ``mcap_raw.write_raw_messages`` registers schemas and
    channels by id, so a directory whose files reuse an id for a different topic would
    otherwise be written under the wrong channel.
    """
    schema_ids: dict[tuple[int, int], int] = {}
    channel_ids: dict[tuple[int, int], int] = {}
    for file_index, mcap_file in enumerate(mcap_files):
        for source_schema, source_channel, message in mcap_raw.iter_raw_messages([mcap_file]):
            schema = None
            if source_schema is not None:
                key = (file_index, source_schema.id)
                schema_ids.setdefault(key, len(schema_ids) + 1)
                schema = dataclasses.replace(source_schema, id=schema_ids[key])
            key = (file_index, source_channel.id)
            channel_ids.setdefault(key, len(channel_ids) + 1)
            channel = dataclasses.replace(
                source_channel, id=channel_ids[key], schema_id=schema.id if schema else 0
            )
            yield schema, channel, message


def kept_records(
    mcap_files: list[pathlib.Path],
    sensors: dict,
    result: TactileAnalysis,
    drop_other_topics: bool = False,
) -> Iterator[mcap_raw.RawRecord]:
    """Yield the raw records of the reduced log (per file in log-time order, files in order).

    Tactile frames are kept when the analysis kept them; other topics pass through
    unless ``drop_other_topics``. Frames are matched by (topic, frame index), checked
    against the log time recorded during analysis.
    """
    counters: dict[str, int] = {}
    for record in _with_global_ids(mcap_files):
        topic = record[1].topic
        if topic not in sensors:
            if not drop_other_topics:
                yield record
            continue
        index = counters.get(topic, 0)
        counters[topic] = index + 1
        key = (topic, index)
        if result.log_times.get(key) != record[2].log_time:
            raise RuntimeError(f"Tactile frame order changed between passes on {topic!r}")
        if key in result.kept_frames:
            yield record


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = ReduceTactile
