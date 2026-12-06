"""Taxel (non-camera) tactile frames: XELA uSkin and Contactile PapillArray.

Messages come through Bagel's existing readers (``bagel_mcp.tactile.logs``: MCAP,
ROS 1 ``.bag``, ROS 2 ``.db3``). Both vendors publish custom ROS message types; MCAP
schema records and ROS 1 bag connection headers store the definitions, and the bag
reader registers them, so no vendor package is needed. A ROS 2 bag must embed its
definitions (rosbag2 does from Iron on) for custom types to decode.

Message layouts (from the vendors' ROS drivers):

- XELA ``xela_server`` / ``xela_server_ros2`` ``SensStream``: ``SensorFull[] sensors``;
  each ``SensorFull`` has ``uint32 message``, ``float64 time``, ``string model``,
  ``uint8 sensor_pos``, ``Taxel[] taxels`` (``uint16 x, y, z`` raw) and ``Forces[]
  forces`` (``float32 x, y, z``, may be empty). No header: the frame time is the MCAP
  log time; ``time`` is kept as ``vendor_time_ns``.
- Contactile ``papillarray_ros_v2`` ``SensorState``: ``Header header``, ``int64 tus``,
  ``PillarState[] pillars`` (``dX dY dZ`` mm, ``fX fY fZ`` N, ``bool in_contact``,
  ``int32 slip_state``), global force/torque and ``bool is_contact``. Community ROS 2
  ports spell the fields in lower case (``dx``, ``fx``); both spellings are read.

Taxel counts come from each message, never from configuration.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

import numpy as np

from bagel_mcp.tactile.logs import TactileLog

SECOND_NS = 1_000_000_000
# PapillArray slip_state SLIPPED, from Contactile's PTSDK header PTSDKConstants.h:
# INELIGIBLE -2, LOST_CONTACT -1, CONTACT_AT_START 1, TLOADING 2, SLIPPED 3. Checked
# against the copy vendored with papillarray_ros_v2 (next to libPTSDK.a) and against
# the community ROS 2 port's copy. The vendor sets slip_state only while its own slip
# detection runs (SensorState.is_sd_active), so vendor_slip also requires it.
PAPILLARRAY_SLIPPED = 3


class UnsupportedTaxelMessageError(ValueError):
    """A message does not have the layout its sensor model's ``source.format`` expects."""


@dataclass
class TaxelFrame:
    """One sensor's taxel readings from one message.

    ``values`` is ``n_taxels x 3`` (x, y, z; z is the normal axis) in the signal's units.
    """

    topic: str
    frame_index: int  # 0-based position of the message on its topic
    timestamp_ns: int  # header stamp when the message has one, else the MCAP log time
    log_time_ns: int
    sensor_pos: int | None  # XELA bus position; None for one-sensor-per-topic formats
    values: np.ndarray
    vendor: dict = field(default_factory=dict)


def _stamp_ns(header: object) -> int:
    stamp = getattr(header, "stamp", None)
    if stamp is None:
        return 0
    if hasattr(stamp, "nanosec"):  # ROS 2
        return int(stamp.sec) * SECOND_NS + int(stamp.nanosec)
    return int(stamp.secs) * SECOND_NS + int(stamp.nsecs)  # ROS 1


def _field(obj: object, *names: str) -> object:
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    raise UnsupportedTaxelMessageError(f"message has none of the fields {names}")


def _xyz(items: Iterable[object], names: tuple[tuple[str, ...], ...]) -> np.ndarray:
    rows = [[float(_field(item, *axis)) for axis in names] for item in items]
    return np.asarray(rows, dtype=np.float32).reshape(-1, 3)


def xela_frames(
    msg: object, signal: str | Callable[[int], str]
) -> Iterator[tuple[int, np.ndarray, dict]]:
    """Per sensor of a ``SensStream``: (sensor_pos, n x 3 values, vendor fields).

    ``signal`` is one signal for every sensor, or a function of ``sensor_pos`` (per-unit
    overrides can pick ``taxels`` for one sensor on the bus and ``forces`` for another).
    """
    sensors = getattr(msg, "sensors", None)
    if sensors is None:
        raise UnsupportedTaxelMessageError("not an XELA SensStream (no 'sensors' field)")
    for sensor in sensors:
        pos = int(sensor.sensor_pos)
        wanted = signal(pos) if callable(signal) else signal
        items = sensor.taxels if wanted == "taxels" else sensor.forces
        values = _xyz(items, (("x",), ("y",), ("z",)))
        if values.shape[0] == 0:
            hint = "; forces are filled only when the server computes them" * (wanted == "forces")
            raise UnsupportedTaxelMessageError(
                f"XELA sensor_pos {pos} has no {wanted!r} values{hint}"
            )
        vendor = {"vendor_time_ns": round(float(sensor.time) * SECOND_NS)}
        yield pos, values, vendor


def papillarray_frame(msg: object, signal: str) -> tuple[np.ndarray, dict]:
    """Read a ``SensorState`` as (n_pillars x 3 values, vendor fields)."""
    pillars = getattr(msg, "pillars", None)
    if pillars is None:
        raise UnsupportedTaxelMessageError("not a PapillArray SensorState (no 'pillars' field)")
    prefix = "f" if signal == "force" else "d"
    names = tuple((f"{prefix}{a.upper()}", f"{prefix}{a}") for a in "xyz")
    values = _xyz(pillars, names)
    if values.shape[0] == 0:
        raise UnsupportedTaxelMessageError("PapillArray SensorState has no pillars")
    slip_states = [int(p.slip_state) for p in pillars]
    vendor = {
        "vendor_contact": bool(msg.is_contact),
        "vendor_contact_taxels": sum(bool(p.in_contact) for p in pillars),
        "vendor_slip": bool(getattr(msg, "is_sd_active", True))
        and any(s == PAPILLARRAY_SLIPPED for s in slip_states),
        "vendor_slip_state_max": max(slip_states),
        "vendor_time_ns": int(msg.tus) * 1000,
    }
    return values, vendor


def iter_taxel_frames(
    log: TactileLog,
    sources: dict[str, tuple[str, str]],
    signal_for: Callable[[str, int | None], str] | None = None,
) -> Iterator[TaxelFrame]:
    """Yield frames of the mapped topics in recorded order.

    Args:
        log: The recorded log (``bagel_mcp.tactile.logs.open_log``).
        sources: Topic -> (source format, default signal), from each model's config.
        signal_for: Optional (topic, sensor_pos) -> signal for one sensor, applied before
            its values are extracted (per-unit overrides); ``sensor_pos`` is None for
            one-sensor-per-topic formats.

    """
    if not sources:
        return
    types = log.topic_types()
    for topic, index, log_time, msg in log.iter_messages(sorted(sources)):
        fmt, default = sources[topic]

        def per_sensor(pos: int | None, topic: str = topic, default: str = default) -> str:
            return signal_for(topic, pos) if signal_for is not None else default

        try:
            if fmt == "xela_sensstream":
                for pos, values, vendor in xela_frames(msg, per_sensor):
                    yield TaxelFrame(topic, index, log_time, log_time, pos, values, vendor)
            else:
                values, vendor = papillarray_frame(msg, per_sensor(None))
                stamp = _stamp_ns(getattr(msg, "header", None)) or log_time
                yield TaxelFrame(topic, index, stamp, log_time, None, values, vendor)
        except UnsupportedTaxelMessageError as error:
            raise UnsupportedTaxelMessageError(
                f"{topic!r} ({types.get(topic) or 'no type'}) as {fmt}: {error}"
            ) from error
