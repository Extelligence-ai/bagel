"""SYNTHETIC taxel fixtures: modelled XELA and PapillArray streams, not recorded data.

Builds two committed MCAP fixtures (regenerate with
``uv run python -m test.tactile.synthetic_taxels``). Every value comes from a
deterministic model, so the fixtures carry ground truth and no third-party data. They
are small on purpose and are NOT a stand-in for real sensor statistics: no reduction
or accuracy number measured on them is a claim about real sensors.

A rebuild reproduces the committed files only with the locked dependencies on the same
kind of CPU they were made on (arm64). Two things change the bytes:
- the CPU's SIMD path for float32 ``np.exp`` in ``_blob``: x86_64 with AVX2 or AVX-512,
  which every CI runner has, rounds 1-2 ulp differently. Both PapillArray files then
  change, since their forces are stored as floats. The XELA file survives today's x86
  differences only because its counts are rounded to integers and those differences
  happen to round the same way; other 1-ulp changes flip a count;
- the ``mcap`` and ``zstandard`` versions (writer and chunk compression).
Tests that need a variant build their reference with the same builder in the same
run; they never compare a rebuild with the committed file.

- ``synthetic_xela_ros2.mcap``: ``/xServTopic``, ``xela_server_ros2/msg/SensStream``
  (ROS 2 CDR) at 100 Hz, two 4x4 uSkin-like sensors (``sensor_pos`` 1 and 2) with raw
  uint16 x, y, z and an empty ``forces`` list, as the XELA server publishes them.
- ``synthetic_papillarray_ros1.mcap``: ``/hub_0/sensor_0``,
  ``papillarray_ros_v2/SensorState`` (ROS 1 encoding) at 250 Hz, nine pillars with
  forces in N, displacements in mm, and the sensor's own ``in_contact`` /
  ``slip_state`` / ``is_contact`` flags.
- ``synthetic_papillarray_ros2.mcap``: the same stream (same seed) as the community
  ROS 2 port publishes it (``papillarray_interfaces/msg/SensorState``, lower-case
  field names, int64 ids), because Bagel's pipeline engine reads ROS 2 MCAP but not
  ``ros1msg`` schemas (see the PR's blocker notes); the ROS 1 file is read directly.

Each fixture also has ``/robot/status`` (``std_msgs/String``, 10 Hz). Each sensor goes
idle -> press -> hold -> tangential load and slide -> release -> idle.
"""

from __future__ import annotations

import io
import pathlib
import struct
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from mcap.writer import Writer as McapWriter
from mcap_ros2.writer import Writer as Ros2Writer

FIXTURES = pathlib.Path(__file__).with_name("fixtures")
XELA_FIXTURE = FIXTURES / "synthetic_xela_ros2.mcap"
PAPILLARRAY_FIXTURE = FIXTURES / "synthetic_papillarray_ros1.mcap"
PAPILLARRAY_ROS2_FIXTURE = FIXTURES / "synthetic_papillarray_ros2.mcap"
START_NS = 1_700_000_000_000_000_000
DURATION_S = 6.0
XELA_HZ = 100
PAPILLARRAY_HZ = 250
SECOND = 1_000_000_000


@dataclass(frozen=True)
class Phase:
    """Ground-truth timeline of one synthetic sensor, seconds from the start."""

    press: float
    hold: float  # full depth
    slide: float  # tangential load starts rising: the object slides
    slide_end: float
    release: float  # starts lifting
    lifted: float  # contact gone


XELA_PHASES = {
    1: Phase(press=1.5, hold=1.8, slide=2.4, slide_end=3.0, release=3.4, lifted=3.7),
    2: Phase(press=3.9, hold=4.2, slide=4.6, slide_end=5.0, release=5.2, lifted=5.5),
}
PAPILLARRAY_PHASE = Phase(press=2.0, hold=2.2, slide=2.8, slide_end=3.4, release=3.8, lifted=4.0)


def depth(t: float, phase: Phase) -> float:
    """Indentation depth in [0, 1]."""
    if t < phase.press or t >= phase.lifted:
        return 0.0
    if t < phase.hold:
        return (t - phase.press) / (phase.hold - phase.press)
    if t < phase.release:
        return 1.0
    return 1.0 - (t - phase.release) / (phase.lifted - phase.release)


def shear(t: float, phase: Phase) -> float:
    """Tangential load in [0, 1]: ramps while sliding, then held until release."""
    if t < phase.slide or t >= phase.lifted:
        return 0.0
    load = min(1.0, (t - phase.slide) / (phase.slide_end - phase.slide))
    return load * min(1.0, depth(t, phase))


def _blob(side: int) -> np.ndarray:
    """Contact footprint over a side x side grid, peak 1 at the centre."""
    y, x = np.mgrid[0:side, 0:side].astype(np.float32)
    c = (side - 1) / 2
    return np.exp(-((x - c) ** 2 + (y - c) ** 2) / (2 * (0.45 * side) ** 2)).ravel()


# ---- XELA (ROS 2) --------------------------------------------------------------

_XELA_MSGDEF = """xela_server_ros2/SensorFull[] sensors
================================================================================
MSG: xela_server_ros2/SensorFull
uint32 message
float64 time
string model
uint8 sensor_pos
xela_server_ros2/Taxel[] taxels
xela_server_ros2/Forces[] forces
================================================================================
MSG: xela_server_ros2/Taxel
uint16 x
uint16 y
uint16 z
================================================================================
MSG: xela_server_ros2/Forces
float32 x
float32 y
float32 z
"""
XELA_BASE = np.array([32000.0, 31000.0, 20000.0])  # raw counts at rest
XELA_PRESS = 600.0  # z counts at the footprint centre, full depth
XELA_SHEAR = 1500.0  # x counts at the footprint centre, full tangential load
XELA_NOISE = 2.0


def xela_values(t: float, phase: Phase, rng: np.random.Generator) -> np.ndarray:
    """One 16 x 3 raw uint16 reading of a 4x4 sensor."""
    blob = _blob(4)
    values = np.tile(XELA_BASE, (16, 1))
    values[:, 2] += XELA_PRESS * depth(t, phase) * blob
    values[:, 0] += XELA_SHEAR * shear(t, phase) * blob
    values += rng.normal(0.0, XELA_NOISE, values.shape)
    return np.clip(np.rint(values), 0, 65535).astype(np.uint16)


def build_xela(
    path: pathlib.Path = XELA_FIXTURE,
    phases: dict[int, Phase] = XELA_PHASES,
    seed: int = 20261206,
) -> pathlib.Path:
    """Write the XELA fixture (or another grasp timeline per ``sensor_pos``) deterministically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    with open(path, "wb") as stream:
        writer = Ros2Writer(stream)
        sens = writer.register_msgdef("xela_server_ros2/msg/SensStream", _XELA_MSGDEF)
        status = writer.register_msgdef("std_msgs/msg/String", "string data\n")
        records = []
        for i in range(int(DURATION_S * XELA_HZ)):
            t = i / XELA_HZ
            sensors = []
            for pos, phase in phases.items():
                values = xela_values(t, phase, rng)
                sensors.append(
                    {
                        "message": i,
                        "time": 1_700_000_000.0 + t,
                        "model": "uSPa44",
                        "sensor_pos": pos,
                        "taxels": [{"x": int(x), "y": int(y), "z": int(z)} for x, y, z in values],
                        "forces": [],
                    }
                )
            ts = START_NS + round(t * SECOND)
            records.append((ts, 0, "/xServTopic", sens, {"sensors": sensors}))
        for i in range(int(DURATION_S * 10)):
            ts = START_NS + round(i / 10 * SECOND) + 3_000_000
            records.append((ts, 1, "/robot/status", status, {"data": f"tick {i}"}))
        for ts, _, topic, schema, msg in sorted(records, key=lambda r: (r[0], r[1])):
            writer.write_message(topic, schema, msg, log_time=ts, publish_time=ts)
        writer.finish()
    return path


# ---- PapillArray (ROS 1) -------------------------------------------------------

_HEADER_DEF = """================================================================================
MSG: std_msgs/Header
uint32 seq
time stamp
string frame_id
"""
PAPILLARRAY_MSGDEF = (
    """Header header
int64 tus
PillarState[] pillars
float32 gfX
float32 gfY
float32 gfZ
float32 gtX
float32 gtY
float32 gtZ
float32 friction_est
float32 target_grip_force
bool is_sd_active
bool is_ref_loaded
bool is_contact
"""
    + _HEADER_DEF
    + """================================================================================
MSG: papillarray_ros_v2/PillarState
Header header
int32 id
float32 dX
float32 dY
float32 dZ
float32 fX
float32 fY
float32 fZ
bool in_contact
int32 slip_state
"""
)
PAPILLARRAY_PRESS = 2.0  # N normal at the centre pillar, full depth
PAPILLARRAY_SHEAR = 1.5  # N tangential at the centre pillar, full load
PAPILLARRAY_NOISE = 0.005  # N
PAPILLARRAY_COMPLIANCE = 0.5  # mm per N, displacement = compliance * force
VENDOR_CONTACT_N = 0.5  # the vendor's per-pillar contact threshold (PTSDKConstants.h)


def papillarray_forces(t: float, phase: Phase, rng: np.random.Generator) -> np.ndarray:
    """One 9 x 3 force reading (N) of a 3x3 PapillArray."""
    blob = _blob(3)
    forces = np.zeros((9, 3))
    forces[:, 2] = PAPILLARRAY_PRESS * depth(t, phase) * blob
    forces[:, 0] = PAPILLARRAY_SHEAR * shear(t, phase) * blob
    return forces + rng.normal(0.0, PAPILLARRAY_NOISE, forces.shape)


def _ros1_header(seq: int, ts: int, frame_id: str) -> bytes:
    name = frame_id.encode()
    return struct.pack("<III", seq, ts // SECOND, ts % SECOND) + struct.pack("<I", len(name)) + name


def papillarray_message(seq: int, ts: int, t: float, forces: np.ndarray) -> bytes:
    """Serialize one ``papillarray_ros_v2/SensorState`` in ROS 1 wire format."""
    out = io.BytesIO()
    out.write(_ros1_header(seq, ts, "hub_0/sensor_0"))
    out.write(struct.pack("<q", round(t * 1e6)))
    out.write(struct.pack("<I", len(forces)))
    sliding = PAPILLARRAY_PHASE.slide <= t < PAPILLARRAY_PHASE.slide_end
    in_contact = forces[:, 2] > VENDOR_CONTACT_N
    for pillar, (fx, fy, fz) in enumerate(forces):
        out.write(_ros1_header(seq, ts, f"pillar_{pillar}"))
        out.write(struct.pack("<i", pillar))
        d = PAPILLARRAY_COMPLIANCE * np.array([fx, fy, fz])
        out.write(struct.pack("<6f", *d, fx, fy, fz))
        state = (3 if sliding else 1) if in_contact[pillar] else -2
        out.write(struct.pack("<?i", bool(in_contact[pillar]), state))
    gf = forces.sum(axis=0)
    out.write(struct.pack("<8f", *gf, 0.0, 0.0, 0.0, -1.0, -1.0))
    out.write(struct.pack("<???", True, True, bool(in_contact.any())))
    return out.getvalue()


def build_papillarray(path: pathlib.Path = PAPILLARRAY_FIXTURE) -> pathlib.Path:
    """Write the PapillArray fixture deterministically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(20261207)
    with open(path, "wb") as stream:
        writer = McapWriter(stream)
        writer.start(profile="ros1", library="bagel synthetic tactile fixture")
        state_schema = writer.register_schema(
            "papillarray_ros_v2/SensorState", "ros1msg", PAPILLARRAY_MSGDEF.encode()
        )
        string_schema = writer.register_schema("std_msgs/String", "ros1msg", b"string data\n")
        state_channel = writer.register_channel("/hub_0/sensor_0", "ros1", state_schema)
        string_channel = writer.register_channel("/robot/status", "ros1", string_schema)
        records = []
        for i in range(int(DURATION_S * PAPILLARRAY_HZ)):
            t = i / PAPILLARRAY_HZ
            ts = START_NS + round(t * SECOND)
            data = papillarray_message(i, ts, t, papillarray_forces(t, PAPILLARRAY_PHASE, rng))
            records.append((ts, state_channel, data))
        for i in range(int(DURATION_S * 10)):
            ts = START_NS + round(i / 10 * SECOND) + 3_000_000
            text = f"tick {i}".encode()
            records.append((ts, string_channel, struct.pack("<I", len(text)) + text))
        for seq, (ts, channel, data) in enumerate(sorted(records, key=lambda r: (r[0], r[1]))):
            writer.add_message(channel, log_time=ts, data=data, publish_time=ts, sequence=seq)
        writer.finish()
    return path


_PAPILLARRAY_ROS2_MSGDEF = """std_msgs/Header header
int64 tus
papillarray_interfaces/PillarState[] pillars
float32 gfx
float32 gfy
float32 gfz
float32 gtx
float32 gty
float32 gtz
float32 friction_est
float32 target_grip_force
bool is_sd_active
bool is_ref_loaded
bool is_contact
================================================================================
MSG: papillarray_interfaces/PillarState
int64 id
float32 dx
float32 dy
float32 dz
float32 fx
float32 fy
float32 fz
bool in_contact
int64 slip_state
================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
"""


def papillarray_ros2_message(ts: int, t: float, forces: np.ndarray) -> dict:
    """One ``papillarray_interfaces/msg/SensorState`` dict (the ROS 2 port's layout)."""
    sliding = PAPILLARRAY_PHASE.slide <= t < PAPILLARRAY_PHASE.slide_end
    in_contact = forces[:, 2] > VENDOR_CONTACT_N
    pillars = []
    for pillar, (fx, fy, fz) in enumerate(forces):
        dx, dy, dz = (PAPILLARRAY_COMPLIANCE * np.array([fx, fy, fz])).tolist()
        state = (3 if sliding else 1) if in_contact[pillar] else -2
        pillars.append(
            {
                "id": pillar,
                **{"dx": dx, "dy": dy, "dz": dz, "fx": float(fx), "fy": float(fy)},
                "fz": float(fz),
                "in_contact": bool(in_contact[pillar]),
                "slip_state": state,
            }
        )
    gf = forces.sum(axis=0).tolist()
    return {
        "header": {
            "stamp": {"sec": ts // SECOND, "nanosec": ts % SECOND},
            "frame_id": "hub_0/sensor_0",
        },
        "tus": round(t * 1e6),
        "pillars": pillars,
        **{"gfx": gf[0], "gfy": gf[1], "gfz": gf[2], "gtx": 0.0, "gty": 0.0, "gtz": 0.0},
        "friction_est": -1.0,
        "target_grip_force": -1.0,
        "is_sd_active": True,
        "is_ref_loaded": True,
        "is_contact": bool(in_contact.any()),
    }


def build_papillarray_ros2(
    path: pathlib.Path = PAPILLARRAY_ROS2_FIXTURE, stamp: Callable[[int], int] | None = None
) -> pathlib.Path:
    """Write the ROS 2 PapillArray fixture deterministically (same values as ROS 1).

    ``stamp`` maps each message's log time to its header stamp (a driver clock that
    stalls or repeats); the default stamps it with the log time.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(20261207)
    with open(path, "wb") as stream:
        writer = Ros2Writer(stream)
        state = writer.register_msgdef(
            "papillarray_interfaces/msg/SensorState", _PAPILLARRAY_ROS2_MSGDEF
        )
        status = writer.register_msgdef("std_msgs/msg/String", "string data\n")
        records = []
        for i in range(int(DURATION_S * PAPILLARRAY_HZ)):
            t = i / PAPILLARRAY_HZ
            ts = START_NS + round(t * SECOND)
            forces = papillarray_forces(t, PAPILLARRAY_PHASE, rng)
            msg = papillarray_ros2_message(stamp(ts) if stamp else ts, t, forces)
            records.append((ts, 0, "/hub_0/sensor_0", state, msg))
        for i in range(int(DURATION_S * 10)):
            ts = START_NS + round(i / 10 * SECOND) + 3_000_000
            records.append((ts, 1, "/robot/status", status, {"data": f"tick {i}"}))
        for ts, _, topic, schema, msg in sorted(records, key=lambda r: (r[0], r[1])):
            writer.write_message(topic, schema, msg, log_time=ts, publish_time=ts)
        writer.finish()
    return path


if __name__ == "__main__":
    import platform
    import sys

    if platform.machine().lower() in ("x86_64", "amd64"):
        print("note: x86_64 AVX2/AVX-512 rebuilds may differ in bytes", file=sys.stderr)  # noqa: T201
    print(build_xela())  # noqa: T201 -- CLI output
    print(build_papillarray())  # noqa: T201
    print(build_papillarray_ros2())  # noqa: T201
