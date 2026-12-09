"""Run calibration and detection over every mapped taxel topic of an MCAP log.

The taxel counterpart of :mod:`bagel_mcp.tactile.analyze`, sharing its pieces:
calibration and its store by ``sensor_id``, the hysteresis and event extraction, the
padded kept windows and the ``tactile_events`` / ``tactile_calibration`` tables. One
streaming pass; each unit buffers only its calibration search window.

Sensor identity: a mapping's ``sensor_id`` (and ``finger_id``) may use ``{sensor_pos}``
for formats that carry several sensors per message (XELA), next to the regex groups
the vision mapping already supports, e.g. ``sensor_id: "xela_{side}_{sensor_pos}"``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import numpy as np
import pyarrow as pa

from bagel_mcp.tactile import events as ev
from bagel_mcp.tactile import schema
from bagel_mcp.tactile.calibration import (
    TAXEL_WINDOW_RULE,
    Calibration,
    CalibrationStore,
    ContactTest,
    calibrate,
    taxel_window,
)
from bagel_mcp.tactile.config import SensorMapping, TactileConfig, TaxelModelConfig
from bagel_mcp.tactile.logs import TactileLog
from bagel_mcp.tactile.taxel_detect import TaxelDetector, release_windows
from bagel_mcp.tactile.taxels import TaxelFrame, iter_taxel_frames

SECOND_NS = 1_000_000_000


@dataclass(frozen=True)
class TaxelTopic:
    """A topic claimed by a taxel mapping, with its regex groups for id templates."""

    topic: str
    mapping: SensorMapping
    groups: dict[str, str]

    def ids(self, sensor_pos: int | None) -> tuple[str, str | None]:
        """Resolve ``sensor_id`` and ``finger_id`` for one sensor of this topic."""
        values = dict(self.groups)
        if sensor_pos is not None:
            values["sensor_pos"] = str(sensor_pos)
        try:
            sensor_id = self.mapping.sensor_id.format(**values)
            finger = self.mapping.finger_id
            return sensor_id, finger.format(**values) if finger else None
        except (KeyError, IndexError) as error:
            raise ValueError(
                f"sensor mapping template {error} on {self.topic!r} has no matching regex "
                "group" + ("" if sensor_pos is not None else " ({sensor_pos} is XELA only)")
            ) from error


def resolve_taxel_topics(topics: list[str], mappings: list[SensorMapping]) -> dict[str, TaxelTopic]:
    """Assign each topic at most one mapping; ambiguity is an error, never a guess.

    Every mapping must match at least one topic, as on the camera path: a typo would
    otherwise pass that sensor's messages through unreduced.
    """
    resolved: dict[str, TaxelTopic] = {}
    for topic in topics:
        hits = [m for m in mappings if m.matches(topic)]
        if len(hits) > 1:
            raise ValueError(f"Topic {topic!r} matches more than one sensor mapping")
        if not hits:
            continue
        groups: dict[str, str] = {}
        if hits[0].topic_regex is not None:
            match = re.fullmatch(hits[0].topic_regex, topic)
            groups = {k: v for k, v in (match.groupdict() if match else {}).items() if v}
        resolved[topic] = TaxelTopic(topic, hits[0], groups)
    unmatched = [m for m in mappings if not any(m.matches(t) for t in topics)]
    if unmatched:
        names = [m.topic if m.topic is not None else f"regex {m.topic_regex}" for m in unmatched]
        raise ValueError(
            f"Sensor mapping(s) {names} match no topic in this log; topics: {sorted(topics)}"
        )
    return resolved


@dataclass
class _Unit:
    sensor_id: str
    sensor_model: str
    finger_id: str | None
    config: TaxelModelConfig
    detector: TaxelDetector | None = None
    buffer: list[TaxelFrame] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    calibration: Calibration | None = None
    recalibrate: bool = False  # its stored calibration predates the window rule


@dataclass
class TaxelAnalysis:
    """Everything one taxel analysis pass produced."""

    frames: pa.Table  # tactile_taxel_frames
    events: pa.Table
    calibration: pa.Table
    kept_windows: dict[str, list[tuple[int, int]]]  # sensor_id -> merged windows (ns)
    kept_frames: set[tuple[str, int]]  # (topic, message index) to keep in the reduced log
    log_times: dict[tuple[str, int], int]  # (topic, message index) -> MCAP log time
    # sensor_id -> the calibration (arrays included) this pass detected against.
    calibrations: dict[str, Calibration] = field(default_factory=dict)
    # What event times and kept windows are on: "header" or "log_time" (stalled stamps).
    clock: str = "header"
    # Read by the shared keep filter: a message with no row here (an XELA message that
    # lists no sensors) is dropped instead of failing the order check.
    drops_rowless_messages: bool = True


# The message type each source format reads, by the type's last path segment, so a
# mapping to the wrong topic fails with a clear error instead of a missing field.
_EXPECTED_TYPES = {"xela_sensstream": "SensStream", "papillarray_sensorstate": "SensorState"}


def _check_types(log: TactileLog, topics: dict[str, TaxelTopic], config: TactileConfig) -> None:
    types = log.topic_types()
    for topic, claim in topics.items():
        model = config.model(claim.mapping.sensor_model)
        if not isinstance(model, TaxelModelConfig):
            raise ValueError(
                f"sensor_model {claim.mapping.sensor_model!r} is not a taxel sensor; use "
                "bagel_mcp.pipeline.tasks.reduce.tactile for camera-based sensors"
            )
        expected = _EXPECTED_TYPES[model.source.format]
        type_name = types.get(topic, "")
        if type_name.rsplit("/", 1)[-1] != expected:
            raise ValueError(
                f"Topic {topic!r} is {type_name or 'untyped'}, but sensor_model "
                f"{claim.mapping.sensor_model!r} reads {model.source.format} "
                f"(a .../{expected} message); check the sensor mapping"
            )


def _check_overrides_early(config: TactileConfig, topics: dict[str, TaxelTopic]) -> None:
    """Refuse override ids no mapping can produce, before any frame is read.

    XELA ids are only known once ``{sensor_pos}`` values appear in the data, so an id
    is accepted here when it fits a mapping's template (``{sensor_pos}`` as digits);
    the exact check runs again after detection.
    """
    patterns = []
    for claim in topics.values():
        template = re.escape(claim.mapping.sensor_id)
        for name, value in claim.groups.items():
            template = template.replace(re.escape("{" + name + "}"), re.escape(value))
        patterns.append(re.compile(template.replace(re.escape("{sensor_pos}"), r"\d+")))
    unknown = sorted(i for i in config.override_ids if not any(p.fullmatch(i) for p in patterns))
    if unknown:
        raise ValueError(
            f"overrides for unknown sensor_id(s) {unknown}; mapped sensor ids: "
            f"{sorted(c.mapping.sensor_id for c in topics.values())}"
        )


def _settings(config: TaxelModelConfig, n_taxels: int) -> dict:
    """Return the settings a stored baseline depends on (changing one invalidates it)."""
    cal = config.calibration
    settings = {
        "sensor_kind": config.sensor_kind,
        "method": cal.method,
        "n_reference_frames": cal.n_reference_frames,
        "search_seconds": cal.search_seconds,
        "max_search_frames": cal.max_search_frames,
        "sigma_floor": cal.sigma_floor,
        "format": config.source.format,
        "signal": config.source.signal,
        "n_taxels": n_taxels,
    }
    if cal.method == "lowest_variance_window":
        # Which still window the baseline came from. Calibrations stored by another
        # rule (none: 2.5.12 and earlier, the stillest window; 2.5.13 to 2.5.17, the
        # earliest still window, which is a hold when the run starts in contact)
        # count as a mismatch and are recomputed. Only this method has the key, so a
        # stored median_first_n calibration still matches.
        settings["window_rule"] = WINDOW_RULE
    return settings


def _outdated_window_rule(unit: _Unit, calibration: Calibration) -> bool:
    """Say whether a stored calibration differs from today's settings only in window rule."""
    n_taxels = int(calibration.reference.shape[0])
    expected = {"sensor_model": unit.sensor_model, **_settings(unit.config, n_taxels)}
    stored = {"sensor_model": calibration.sensor_model, **calibration.settings}
    changed = {k for k in expected if stored.get(k) != expected[k]}
    return changed == {"window_rule"}


# A taxel at rest and a taxel under a steady press are equally still: only noise
# moves either. Picking the stillest window by a hair would make the baseline a
# coin toss between the idle start and the first hold, and a hold baseline inverts
# contact (idle reads as contact, the grasp as idle), so the real slide is missed
# and the release unloading reads as slip. The earliest still window wins, unless it
# reads as contact against the least-loaded still window (a run that starts in
# contact, or idles for less than N frames); see ``calibration.taxel_window``.
WINDOW_RULE = TAXEL_WINDOW_RULE


def _contact_test(config: TaxelModelConfig) -> ContactTest:
    return ContactTest(
        k_sigma=config.contact.k_sigma,
        on_thresh=config.contact.on_thresh,
        sigma_floor=config.calibration.sigma_floor,
    )


def _calibration_ready(unit: _Unit) -> bool:
    cal = unit.config.calibration
    if cal.method == "median_first_n":
        return len(unit.buffer) >= cal.n_reference_frames
    # Same bounds as the camera path: T seconds by stamp or log time, whichever
    # advances first, and never more than max_search_frames.
    first, last = unit.buffer[0], unit.buffer[-1]
    span = max(last.timestamp_ns - first.timestamp_ns, last.log_time_ns - first.log_time_ns)
    return span >= cal.search_seconds * SECOND_NS or len(unit.buffer) >= cal.max_search_frames


def _check_stored(unit: _Unit, calibration: Calibration, n_taxels: int) -> None:
    expected = {"sensor_model": unit.sensor_model, **_settings(unit.config, n_taxels)}
    stored = {"sensor_model": calibration.sensor_model, **calibration.settings}
    if stored != expected:
        changed = sorted(k for k in expected if stored.get(k) != expected[k])
        raise ValueError(
            f"The stored calibration of {unit.sensor_id!r} was made with different "
            f"{', '.join(changed)} ({ {k: stored.get(k) for k in changed} } now "
            f"{ {k: expected[k] for k in changed} }); rerun with recalibrate: true"
        )


def _start_detector(
    unit: _Unit,
    store: CalibrationStore,
    recalibrate: bool,
    stored: Calibration | None = None,
    log_time_pass: bool = False,
) -> None:
    """Start the unit's detector on ``stored``, else one store lookup, else a new baseline.

    Exactly one lookup decides: a caller that already loaded the calibration passes it
    as ``stored``, so a concurrent save between two lookups cannot turn "reuse" into
    "calibrate from an empty buffer".
    """
    n_taxels = int(unit.buffer[0].values.shape[0]) if unit.buffer else None
    calibration = stored
    if calibration is None and not recalibrate:
        calibration = store.load(unit.sensor_id)
    if calibration is not None:
        _check_stored(unit, calibration, n_taxels or int(calibration.reference.shape[0]))
        if log_time_pass:
            logging.info(
                "Re-detecting %s on log time with the calibration of this run's first pass",
                unit.sensor_id,
            )
        else:
            logging.info("Reusing stored tactile calibration for %s", unit.sensor_id)
    elif not unit.buffer:
        raise RuntimeError(f"taxel sensor {unit.sensor_id!r}: no stored calibration and no frames")
    else:
        sizes = {f.values.shape for f in unit.buffer}
        if len(sizes) != 1:
            raise ValueError(
                f"taxel sensor {unit.sensor_id!r} changed its taxel count during "
                f"calibration: {sorted(sizes)}"
            )
        cal = unit.config.calibration
        calibration = calibrate(
            np.stack([f.values for f in unit.buffer]),
            sensor_id=unit.sensor_id,
            sensor_model=unit.sensor_model,
            sensor_kind="taxel",
            method=cal.method,
            n_reference_frames=cal.n_reference_frames,
            sigma_floor=cal.sigma_floor,
            window=lambda frames, n: taxel_window(frames, n, _contact_test(unit.config)),
        )
        calibration.settings = _settings(unit.config, int(calibration.reference.shape[0]))
        calibration = store.save(calibration)
    unit.calibration = calibration
    unit.detector = TaxelDetector(unit.config, calibration)


_VENDOR_KEYS = (
    "vendor_contact",
    "vendor_contact_taxels",
    "vendor_slip",
    "vendor_slip_state_max",
    "vendor_time_ns",
)


def _measure(unit: _Unit, frame: TaxelFrame, clock: str) -> None:
    if unit.detector is None:
        raise RuntimeError(f"taxel sensor {unit.sensor_id!r} measured before calibration")
    m = unit.detector.update(frame.values, ev.frame_time(frame, clock), frame.log_time_ns)
    unit.rows.append(
        {
            "timestamp_ns": frame.timestamp_ns,
            "sensor_id": unit.sensor_id,
            "sensor_model": unit.sensor_model,
            "finger_id": unit.finger_id,
            "source_topic": frame.topic,
            "frame_index": frame.frame_index,
            "n_taxels": m.n_taxels,
            "normal_force_sum": m.normal_force_sum,
            "normal_force_max": m.normal_force_max,
            "shear_x_mean": m.shear_x_mean,
            "shear_y_mean": m.shear_y_mean,
            "shear_rate": m.shear_rate,
            "contact_score": m.contact_score,
            "contact_state": m.contact_state,
            "contact_taxels": m.contact_taxels,
            "slip_flag": m.slip_flag,
            **{key: frame.vendor.get(key) for key in _VENDOR_KEYS},
            "_log_time_ns": frame.log_time_ns,
        }
    )


def _feed(
    unit: _Unit, frame: TaxelFrame, store: CalibrationStore, recalibrate: bool, clock: str
) -> None:
    if unit.detector is not None:
        _measure(unit, frame, clock)
        return
    unit.buffer.append(frame)
    if _calibration_ready(unit):
        _start_detector(unit, store, recalibrate)
        for buffered in unit.buffer:
            _measure(unit, buffered, clock)
        unit.buffer.clear()


class _UnitConfigs:
    """Each sensor's config with its per-unit overrides, resolved before any value is read.

    The reader asks for a sensor's ``source.signal`` before extracting its values, so a
    per-unit ``source.signal`` override (``overrides: {PA-1: {source: {signal:
    displacement}}}``) changes what is read, not only what is recorded.
    """

    def __init__(
        self,
        topics: dict[str, TaxelTopic],
        config: TactileConfig,
        sources: dict[str, tuple[str, str]],
    ) -> None:
        self._topics, self._config, self._sources = topics, config, sources
        self._resolved: dict[tuple[str, int | None], TaxelModelConfig] = {}

    def __call__(self, topic: str, pos: int | None) -> TaxelModelConfig:
        key = (topic, pos)
        if key not in self._resolved:
            claim = self._topics[topic]
            sensor_id, _finger = claim.ids(pos)
            resolved = self._config.for_unit(claim.mapping.sensor_model, sensor_id)
            if resolved.source.format != self._sources[topic][0]:  # type: ignore[union-attr]
                raise ValueError(
                    f"overrides for {sensor_id!r} change source.format, which is the message "
                    f"layout of topic {topic!r}; override source.signal only"
                )
            self._resolved[key] = resolved  # type: ignore[assignment]
        return self._resolved[key]

    def signal(self, topic: str, pos: int | None) -> str:
        """Return the signal to read for one sensor."""
        return self(topic, pos).source.signal


def _lookup(
    store: CalibrationStore,
    sensor_id: str,
    recalibrate: bool,
    calibrations: dict[str, Calibration] | None,
) -> Calibration | None:
    """Return the calibration to start on: the first pass's, else the store's one lookup."""
    if calibrations is not None:  # the log-time pass reuses the first pass's baselines
        return calibrations.get(sensor_id)
    return None if recalibrate else store.load(sensor_id)


def _detect(  # noqa: PLR0913
    log: TactileLog,
    topics: dict[str, TaxelTopic],
    config: TactileConfig,
    store: CalibrationStore,
    recalibrate: bool,
    clock: str,
    calibrations: dict[str, Calibration] | None = None,
) -> list[_Unit]:
    """Stream every mapped frame through its unit's calibration and detector."""
    _check_types(log, topics, config)
    _check_overrides_early(config, topics)
    sources: dict[str, tuple[str, str]] = {}
    for topic, claim in topics.items():
        model = config.model(claim.mapping.sensor_model)
        sources[topic] = (model.source.format, model.source.signal)  # type: ignore[union-attr]

    unit_config = _UnitConfigs(topics, config, sources)
    units: dict[tuple[str, int | None], _Unit] = {}
    owners: dict[str, tuple[str, int | None]] = {}
    for frame in iter_taxel_frames(log, sources, unit_config.signal):
        key = (frame.topic, frame.sensor_pos)
        unit = units.get(key)
        if unit is None:
            claim = topics[frame.topic]
            sensor_id, finger_id = claim.ids(frame.sensor_pos)
            if sensor_id in owners:
                raise ValueError(
                    f"sensor_id {sensor_id!r} is mapped to both {owners[sensor_id]} and {key} "
                    "(topic, sensor_pos); give each unit its own id, e.g. with {sensor_pos}"
                )
            owners[sensor_id] = key
            model = claim.mapping.sensor_model
            unit = _Unit(sensor_id, model, finger_id, unit_config(*key))
            units[key] = unit
            stored = _lookup(store, sensor_id, recalibrate, calibrations)
            if stored is not None and _outdated_window_rule(unit, stored):
                logging.warning(
                    "Stored tactile calibration for %s was made by an older window rule "
                    "(%s, now %s) that can baseline on a held press; recalibrating it",
                    sensor_id,
                    stored.settings.get("window_rule", "stillest"),
                    WINDOW_RULE,
                )
                unit.recalibrate, stored = True, None
            if stored is not None:
                _start_detector(
                    unit,
                    store,
                    recalibrate=False,
                    stored=stored,
                    log_time_pass=calibrations is not None,
                )
        _feed(unit, frame, store, recalibrate or unit.recalibrate, clock)
    for unit in units.values():  # streams shorter than the search window
        if unit.detector is None and unit.buffer:
            logging.warning(
                "Taxel stream %s ended inside its calibration window; calibrating on all %d frames",
                unit.sensor_id,
                len(unit.buffer),
            )
            _start_detector(unit, store, recalibrate or unit.recalibrate)
            for buffered in unit.buffer:
                _measure(unit, buffered, clock)
            unit.buffer.clear()
    return sorted(units.values(), key=lambda u: u.sensor_id)


def _event_row(event_id: int, unit: _Unit, event: ev.Event, clock: str) -> dict:
    return {
        "event_id": event_id,
        "sensor_id": unit.sensor_id,
        "sensor_kind": "taxel",
        "event_type": event.event_type,
        "t_start_ns": event.t_start_ns,
        "t_end_ns": event.t_end_ns,
        "peak_contact_area_px": None,  # a pixel count (vision); taxel peaks: peak_contact_taxels
        "peak_flow_mag": None,
        "n_frames": event.n_frames,
        "peak_contact_taxels": event.peak_contact_area_px,
        "peak_shear_rate": event.peak_flow_mag,
        "clock": clock,
    }


def analyze_taxels(  # noqa: PLR0913
    log: TactileLog,
    topics: dict[str, TaxelTopic],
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
) -> TaxelAnalysis:
    """Calibrate (or reuse calibrations), detect, extract events and plan kept messages.

    Same arguments as :func:`bagel_mcp.tactile.analyze.analyze`, with taxel topics.
    ``event_ids`` is the shared id allocator (``events.EventIds``); ``clock`` and
    ``calibrations`` work as there (a second, log-time pass on stalled stamps).
    """
    pre_ns = round((config.pre_seconds if pre_seconds is None else pre_seconds) * SECOND_NS)
    post_ns = round((config.post_seconds if post_seconds is None else post_seconds) * SECOND_NS)
    units = _detect(log, topics, config, store, recalibrate, clock or "header", calibrations)
    if clock is None and ev.warn_on_stalls({u.sensor_id: u.rows for u in units}):
        return analyze_taxels(
            log,
            topics,
            config,
            store,
            recalibrate=recalibrate,
            pre_seconds=pre_seconds,
            post_seconds=post_seconds,
            per_sensor_windows=per_sensor_windows,
            event_ids=event_ids,
            clock="log_time",
            calibrations={u.sensor_id: u.calibration for u in units},
        )
    clock = clock or "header"
    config.check_overrides([u.sensor_id for u in units])

    frame_rows: list[dict] = []
    event_rows: list[dict] = []
    calibration_rows: list[dict] = []
    used: dict[str, Calibration] = {}
    windows: dict[str, list[tuple[int, int]]] = {}
    ids = event_ids or ev.EventIds()
    for unit in units:
        rows = unit.rows
        if unit.calibration is not None:
            calibration_rows.append({**unit.calibration.row(), "clock": clock})
            used[unit.sensor_id] = unit.calibration
        timestamps = ev.clock_times(rows, clock)
        # Lift-off unloads shear with the normal force; that is not slip (see NOTES).
        for first, last in release_windows(
            [r["contact_state"] for r in rows],
            [r["normal_force_sum"] for r in rows],
            unit.config.slip.window_frames,
            unit.config.contact.m_off,
        ):
            for row in rows[first : last + 1]:
                row["slip_flag"] = False
        found = ev.extract_events(
            timestamps,
            [r["contact_state"] for r in rows],
            [r["slip_flag"] for r in rows],
            [r["contact_taxels"] for r in rows],
            [r["shear_rate"] for r in rows],
            unit.config.contact.m_off,
        )
        numbered = ev.number_events(found, timestamps, pre_ns, post_ns, ids)
        event_rows.extend(
            _event_row(event_id, unit, event, clock) for event_id, event in numbered.events
        )
        for row, event_id in zip(rows, numbered.frame_event_ids, strict=True):
            row["event_id"] = event_id
        windows[unit.sensor_id] = numbered.windows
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

    return TaxelAnalysis(
        frames=schema.table(frame_rows, schema.TACTILE_TAXEL_FRAMES),
        events=schema.table(event_rows, schema.TACTILE_EVENTS),
        calibration=schema.table(calibration_rows, schema.TACTILE_CALIBRATION),
        calibrations=used,
        kept_windows=windows,
        kept_frames=kept,
        log_times=log_times,
        clock=clock,
    )
