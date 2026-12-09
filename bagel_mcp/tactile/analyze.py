"""Run calibration and detection over every mapped tactile topic of an MCAP log.

One streaming pass: each unit buffers only its calibration search window (or nothing,
when a stored calibration is reused), then frames flow through its detector and only
per-frame scalars are kept. Produces the three tactile tables and the kept windows.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import cv2
import numpy as np
import pyarrow as pa

from bagel_mcp.tactile import events as ev
from bagel_mcp.tactile import schema
from bagel_mcp.tactile.calibration import (
    VISION_WINDOW_RULE,
    Calibration,
    CalibrationStore,
    ContactTest,
    calibrate,
    vision_window,
)
from bagel_mcp.tactile.config import ModelConfig, ResolvedSensor, TactileConfig
from bagel_mcp.tactile.images import TactileImage
from bagel_mcp.tactile.logs import TactileLog
from bagel_mcp.tactile.vision import VisionDetector, preprocess

SECOND_NS = 1_000_000_000


@dataclass
class _Unit:
    sensor: ResolvedSensor
    config: ModelConfig
    detector: VisionDetector | None = None
    buffer: list[TactileImage] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    calibration: Calibration | None = None


@dataclass
class TactileAnalysis:
    """Everything one analysis pass produced."""

    frames: pa.Table
    events: pa.Table
    calibration: pa.Table
    kept_windows: dict[str, list[tuple[int, int]]]  # sensor_id -> merged windows (ns)
    kept_frames: set[tuple[str, int]]  # (topic, frame_index) to keep in the reduced log
    log_times: dict[tuple[str, int], int]  # (topic, frame_index) -> MCAP log time
    # sensor_id -> the calibration (arrays included) this pass detected against.
    calibrations: dict[str, Calibration] = field(default_factory=dict)
    # What event times and kept windows are on: "header" or "log_time" (stalled stamps).
    clock: str = "header"


def _calibration_ready(unit: _Unit) -> bool:
    cal = unit.config.calibration
    if cal.method == "median_first_n":
        return len(unit.buffer) >= cal.n_reference_frames
    # The search never extends past the first T seconds (by header stamp or by log time,
    # whichever advances first, so stalled stamps cannot buffer the whole log), nor past
    # max_search_frames. With fewer than N frames in that span the window is all of them.
    first, last = unit.buffer[0], unit.buffer[-1]
    span = max(last.timestamp_ns - first.timestamp_ns, last.log_time_ns - first.log_time_ns)
    return span >= cal.search_seconds * SECOND_NS or len(unit.buffer) >= cal.max_search_frames


def _calibration_settings(config: ModelConfig) -> dict:
    """Return the settings a stored reference depends on (changing one invalidates it)."""
    cal = config.calibration
    settings = {
        "sensor_kind": config.sensor_kind,
        "method": cal.method,
        "n_reference_frames": cal.n_reference_frames,
        "search_seconds": cal.search_seconds,
        "max_search_frames": cal.max_search_frames,
        "sigma_floor": cal.sigma_floor,
        "blur_ksize": config.preprocess.blur_ksize,
        "highpass_sigma": config.preprocess.highpass_sigma,
    }
    if cal.method == "lowest_variance_window":
        # Which still window the reference came from. Calibrations stored before the
        # key existed (2.5.17 and earlier took the stillest window, which can be a
        # held press) count as a mismatch and are recomputed once. Only this method
        # has the key, so a stored median_first_n calibration still matches.
        settings["window_rule"] = VISION_WINDOW_RULE
    return settings


# Settings added after calibrations were first stored, with the value a stored
# calibration that predates them was made with.
_SETTINGS_BEFORE = {"highpass_sigma": 0.0}


def _stored_settings(calibration: Calibration) -> dict:
    return {"sensor_model": calibration.sensor_model, **_SETTINGS_BEFORE, **calibration.settings}


def _outdated_window_rule(unit: _Unit, calibration: Calibration) -> bool:
    """Say whether a stored calibration differs from today's settings only in window rule."""
    expected = {"sensor_model": unit.sensor.sensor_model, **_calibration_settings(unit.config)}
    stored = _stored_settings(calibration)
    return {k for k in expected if stored.get(k) != expected[k]} == {"window_rule"}


def _contact_test(config: ModelConfig) -> ContactTest:
    return ContactTest(
        k_sigma=config.contact.k_sigma,
        on_thresh=config.contact.on_thresh,
        sigma_floor=config.calibration.sigma_floor,
    )


def _start_detector(
    unit: _Unit,
    store: CalibrationStore,
    calibration: Calibration | None,
    log_time_pass: bool = False,
) -> None:
    """Start detection with a stored calibration, or calibrate from the buffered frames.

    The caller looks the stored calibration up once; looking it up again here could
    disagree with the first lookup (another run saving in between).
    """
    sensor = unit.sensor
    if calibration is not None:
        expected = {"sensor_model": sensor.sensor_model, **_calibration_settings(unit.config)}
        stored = _stored_settings(calibration)
        if stored != expected:
            changed = sorted(k for k in expected if stored.get(k) != expected[k])
            raise ValueError(
                f"The stored calibration of {sensor.sensor_id!r} was made with different "
                f"{', '.join(changed)} ({ {k: stored.get(k) for k in changed} } now "
                f"{ {k: expected[k] for k in changed} }); rerun with recalibrate: true"
            )
        if log_time_pass:
            logging.info(
                "Re-detecting %s on log time with the calibration of this run's first pass",
                sensor.sensor_id,
            )
        else:
            logging.info("Reusing stored tactile calibration for %s", sensor.sensor_id)
    else:
        if not unit.buffer:
            raise RuntimeError(f"no frames to calibrate {sensor.sensor_id!r} from")
        cal = unit.config.calibration
        stack = np.stack([preprocess(f.gray, unit.config) for f in unit.buffer])
        calibration = calibrate(
            stack,
            sensor_id=sensor.sensor_id,
            sensor_model=sensor.sensor_model,
            sensor_kind=unit.config.sensor_kind,
            method=cal.method,
            n_reference_frames=cal.n_reference_frames,
            sigma_floor=cal.sigma_floor,
            window=lambda frames, n: vision_window(frames, n, _contact_test(unit.config)),
        )
        calibration.settings = _calibration_settings(unit.config)
        calibration = store.save(calibration)
    unit.calibration = calibration
    unit.detector = VisionDetector(unit.config, calibration)


def _measure(unit: _Unit, frame: TactileImage, clock: str) -> None:
    if unit.detector is None:
        raise RuntimeError(f"tactile sensor {unit.sensor.sensor_id!r} measured before calibration")
    m = unit.detector.update(frame.gray, ev.frame_time(frame, clock))
    unit.rows.append(
        {
            "timestamp_ns": frame.timestamp_ns,
            "sensor_id": unit.sensor.sensor_id,
            "sensor_model": unit.sensor.sensor_model,
            "finger_id": unit.sensor.finger_id,
            "source_topic": frame.topic,
            "frame_index": frame.frame_index,
            "width": frame.width,
            "height": frame.height,
            "encoding": frame.encoding,
            "contact_score": m.contact_score,
            "contact_state": m.contact_state,
            "contact_area_px": m.contact_area_px,
            "centroid_x": m.centroid_x,
            "centroid_y": m.centroid_y,
            "flow_mag_mean": m.flow_mag_mean,
            "shear_x": m.shear_x,
            "shear_y": m.shear_y,
            "slip_flag": m.slip_flag,
            "motion_score": m.motion_score,
            "_log_time_ns": frame.log_time_ns,
        }
    )


def analyze(  # noqa: C901, PLR0912, PLR0913, PLR0915 -- one linear pass over the log
    log: TactileLog,
    sensors: dict[str, ResolvedSensor],
    config: TactileConfig,
    store: CalibrationStore,
    *,
    recalibrate: bool = False,
    pre_seconds: float | None = None,
    post_seconds: float | None = None,
    per_sensor_windows: bool = False,
    event_ids: ev.EventIds | None = None,
    clock: str | None = None,
    calibrations: dict[str, Calibration] | None = None,
) -> TactileAnalysis:
    """Calibrate (or reuse calibrations), detect, extract events and plan kept frames.

    Args:
        log: The recorded log (``bagel_mcp.tactile.logs.open_log``).
        sensors: Topic -> resolved sensor identity (see ``config.resolve_topics``).
        config: Thresholds per sensor model with per-unit overrides.
        store: Where calibrations are stored by sensor_id.
        recalibrate: Ignore stored calibrations and compute new ones.
        pre_seconds: Padding kept before each event (default from config).
        post_seconds: Padding kept after each event (default from config).
        per_sensor_windows: Keep each sensor's frames only inside its own events. By
            default the windows of all sensors are united, so a grasp seen by one
            finger keeps the other finger's frames for the same span.
        event_ids: Shared ``event_id`` allocator (default: a new one starting at 0),
            so events of several analyses can share one table.
        clock: ``"header"`` or ``"log_time"``: what detection, events and kept
            windows run on. By default header stamps, unless a sensor's stamps stall
            (``events.find_stall``); then the log is analyzed again on log time.
        calibrations: Use these (by sensor_id) instead of the store: the second,
            log-time pass reuses the first pass's calibrations.

    """
    present = log.image_topics()
    missing = sorted(set(sensors) - set(present))
    if missing:
        raise ValueError(f"Mapped tactile topics are not image topics in this log: {missing}")
    cv2.setNumThreads(config.opencv_threads)
    pre_ns = round((config.pre_seconds if pre_seconds is None else pre_seconds) * SECOND_NS)
    post_ns = round((config.post_seconds if post_seconds is None else post_seconds) * SECOND_NS)

    units = {
        topic: _Unit(sensor, config.for_unit(sensor.sensor_model, sensor.sensor_id))
        for topic, sensor in sensors.items()
    }
    for unit in units.values():
        if unit.config.sensor_kind != "vision":
            raise ValueError(
                f"sensor {unit.sensor.sensor_id!r} is {unit.config.sensor_kind!r}; only "
                "vision (camera) tactile sensors are supported"
            )
        if calibrations is not None:
            stored = calibrations.get(unit.sensor.sensor_id)
        else:
            stored = None if recalibrate else store.load(unit.sensor.sensor_id)
        if stored is not None and _outdated_window_rule(unit, stored):
            logging.warning(
                "Stored tactile calibration for %s was made by an older window rule "
                "(%s, now %s) that can baseline on a held press; recalibrating it",
                unit.sensor.sensor_id,
                stored.settings.get("window_rule", "stillest"),
                VISION_WINDOW_RULE,
            )
            stored = None
        if stored is not None:
            _start_detector(unit, store, stored, log_time_pass=calibrations is not None)

    detect_clock = clock or "header"
    for frame in log.iter_frames(sorted(units)):
        unit = units[frame.topic]
        if unit.detector is not None:
            _measure(unit, frame, detect_clock)
            continue
        unit.buffer.append(frame)
        if _calibration_ready(unit):
            _start_detector(unit, store, None)
            for buffered in unit.buffer:
                _measure(unit, buffered, detect_clock)
            unit.buffer.clear()
    for unit in units.values():  # streams shorter than the search window
        if unit.detector is None and unit.buffer:
            logging.warning(
                "Tactile stream %s ended inside its calibration window; calibrating on all "
                "%d frames",
                unit.sensor.topic,
                len(unit.buffer),
            )
            _start_detector(unit, store, None)
            for buffered in unit.buffer:
                _measure(unit, buffered, detect_clock)
            unit.buffer.clear()

    if clock is None and ev.warn_on_stalls({u.sensor.sensor_id: u.rows for u in units.values()}):
        return analyze(
            log,
            sensors,
            config,
            store,
            recalibrate=recalibrate,
            pre_seconds=pre_seconds,
            post_seconds=post_seconds,
            per_sensor_windows=per_sensor_windows,
            event_ids=event_ids,
            clock="log_time",
            calibrations={u.sensor.sensor_id: u.calibration for u in units.values()},
        )
    clock = detect_clock

    frame_rows: list[dict] = []
    event_rows: list[dict] = []
    calibration_rows: list[dict] = []
    used: dict[str, Calibration] = {}
    windows: dict[str, list[tuple[int, int]]] = {}
    ids = event_ids or ev.EventIds()
    for topic in sorted(units):
        unit = units[topic]
        rows = unit.rows
        if unit.calibration is not None:
            calibration_rows.append({**unit.calibration.row(), "clock": clock})
            used[unit.sensor.sensor_id] = unit.calibration
        timestamps = ev.clock_times(rows, clock)
        found = ev.extract_events(
            timestamps,
            [r["contact_state"] for r in rows],
            [r["slip_flag"] for r in rows],
            [r["contact_area_px"] for r in rows],
            [r["flow_mag_mean"] for r in rows],
            unit.config.contact.m_off,
        )
        numbered = ev.number_events(found, timestamps, pre_ns, post_ns, ids)
        for event_id, event in numbered.events:
            event_rows.append(
                {
                    "event_id": event_id,
                    "sensor_id": unit.sensor.sensor_id,
                    "sensor_kind": unit.config.sensor_kind,
                    "event_type": event.event_type,
                    "t_start_ns": event.t_start_ns,
                    "t_end_ns": event.t_end_ns,
                    "peak_contact_area_px": event.peak_contact_area_px,
                    "peak_flow_mag": event.peak_flow_mag,
                    "n_frames": event.n_frames,
                    "clock": clock,
                }
            )
        for row, event_id in zip(rows, numbered.frame_event_ids, strict=True):
            row["event_id"] = event_id
        windows[unit.sensor.sensor_id] = numbered.windows
        frame_rows.extend(rows)

    united = ev.merge_windows(*windows.values())
    kept: set[tuple[str, int]] = set()
    log_times: dict[tuple[str, int], int] = {}
    for row in frame_rows:
        key = (row["source_topic"], row["frame_index"])
        log_times[key] = row["_log_time_ns"]
        scope = windows[row["sensor_id"]] if per_sensor_windows else united
        if ev.in_windows(ev.clock_times([row], clock)[0], scope):
            kept.add(key)

    return TactileAnalysis(
        frames=schema.table(frame_rows, schema.TACTILE_FRAMES),
        events=schema.table(event_rows, schema.TACTILE_EVENTS),
        calibration=schema.table(calibration_rows, schema.TACTILE_CALIBRATION),
        calibrations=used,
        kept_windows=windows,
        kept_frames=kept,
        log_times=log_times,
        clock=clock,
    )
