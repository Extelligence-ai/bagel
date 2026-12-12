"""Build the SYNTHETIC no-contact runs of the plain-English eval set (evals/nl).

These are idle runs: the same modelled XELA and PapillArray streams as
``test/tactile/synthetic_taxels.py`` (same message types, rates, noise and seeds),
but the sensor is never pressed, so nothing in them is a contact. They exist so
"Which runs never made contact?" has a non-empty answer. Their file names are
neutral (``_b``) on purpose: an agent sees the paths, and "idle" would give the
answer away. Like every synthetic
fixture, no number measured on them is a claim about real sensors.

Regenerate with ``uv run python scripts/build_nl_eval_fixtures.py``.
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "evals" / "nl" / "fixtures"
XELA_B = FIXTURES / "synthetic_xela_b_ros2.mcap"
PAPILLARRAY_B = FIXTURES / "synthetic_papillarray_b_ros2.mcap"
# A phase that starts after the recording ends: depth and shear stay 0 throughout.
NEVER = 1e9
EPS = 1e-9  # float slack when matching scheduled times


def _taxels():  # noqa: ANN202 -- the module only exists with the tactile fixtures
    sys.path.insert(0, str(ROOT))
    from test.tactile import synthetic_taxels

    return synthetic_taxels


def build_xela_idle(path: pathlib.Path = XELA_B) -> pathlib.Path:
    """Two idle XELA sensors (``sensor_pos`` 1 and 2), as in the XELA fixture."""
    st = _taxels()
    idle = st.Phase(NEVER, NEVER, NEVER, NEVER, NEVER, NEVER)
    # Passed, not patched: ``build_xela``'s ``phases`` default is bound when the
    # module loads, so patching ``XELA_PHASES`` would rebuild the pressed fixture.
    return st.build_xela(path, {1: idle, 2: idle})


def build_papillarray_idle(path: pathlib.Path = PAPILLARRAY_B) -> pathlib.Path:
    """One idle PapillArray (ROS 2 layout), as in the PapillArray ROS 2 fixture."""
    st = _taxels()
    idle = st.Phase(NEVER, NEVER, NEVER, NEVER, NEVER, NEVER)
    # Patching works here (unlike XELA): the builder reads PAPILLARRAY_PHASE when called.
    saved = st.PAPILLARRAY_PHASE
    st.PAPILLARRAY_PHASE = idle
    try:
        return st.build_papillarray_ros2(path)
    finally:
        st.PAPILLARRAY_PHASE = saved


# ---- Grasp campaign: four XELA runs, two fingers, one USB dropout -------------------
#
# sensor_pos 1 is the left finger and sensor_pos 2 the right finger on every run. A
# grasp presses both fingers together; a finger "slips" while its tangential load
# ramps (slide..slide_end). A grasp with slide == lifted never slips. Run 3 loses the
# XELA stream from 3.5 s to 4.5 s (100 messages) and logs why on /robot/status.

CAMPAIGN = [FIXTURES / f"synthetic_xela_campaign_run{i}_ros2.mcap" for i in (1, 2, 3, 4)]


def _grasp(press: float, slide: float | None, slide_end: float | None, lifted: float):  # noqa: ANN202
    """Build a grasp: 0.3 s press and release ramps; ``slide`` None means no slip."""
    st = _taxels()
    if slide is None:
        slide, slide_end = lifted, lifted + 1.0
    return st.Phase(press, press + 0.3, slide, slide_end, lifted - 0.3, lifted)


CAMPAIGN_GRASPS = {
    1: {1: [(1.0, 2.0, 2.6, 3.3)], 2: [(1.0, None, None, 3.3)]},
    2: {1: [(1.5, None, None, 4.3)], 2: [(1.5, 2.5, 3.5, 4.3)]},
    3: {1: [(1.0, 2.0, 2.4, 3.1)], 2: [(1.0, 2.0, 2.4, 3.1)]},
    4: {
        1: [(0.8, 1.4, 1.7, 2.4), (3.5, 4.2, 4.9, 5.5)],
        2: [(0.8, None, None, 2.4), (3.5, 4.3, 4.5, 5.5)],
    },
}
CAMPAIGN_GAPS = {3: (3.5, 4.5)}
CAMPAIGN_STATUS = {
    3: {
        3.5: "xela_server: USB link to the sensor bus lost, reconnecting",
        4.5: "xela_server: USB link restored, streaming resumed",
    }
}


def _xela_multi(t: float, phases: list, rng) -> list[tuple[int, int, int]]:  # noqa: ANN001
    """One 4x4 reading with any number of non-overlapping grasps."""
    st = _taxels()
    blob = st._blob(4)
    values = st.np.tile(st.XELA_BASE, (16, 1))
    for phase in phases:
        values[:, 2] += st.XELA_PRESS * st.depth(t, phase) * blob
        values[:, 0] += st.XELA_SHEAR * st.shear(t, phase) * blob
    values += rng.normal(0.0, st.XELA_NOISE, values.shape)
    return [tuple(int(v) for v in row) for row in st.np.clip(st.np.rint(values), 0, 65535)]


def build_campaign_run(run: int, path: pathlib.Path | None = None) -> pathlib.Path:
    """Write campaign run ``run`` (1-4) deterministically."""
    st = _taxels()
    path = path or CAMPAIGN[run - 1]
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = st.np.random.default_rng(20261208 + run)
    phases = {pos: [_grasp(*g) for g in grasps] for pos, grasps in CAMPAIGN_GRASPS[run].items()}
    gap = CAMPAIGN_GAPS.get(run)
    status_text = CAMPAIGN_STATUS.get(run, {})
    with open(path, "wb") as stream:
        writer = st.Ros2Writer(stream)
        sens = writer.register_msgdef("xela_server_ros2/msg/SensStream", st._XELA_MSGDEF)
        status = writer.register_msgdef("std_msgs/msg/String", "string data\n")
        records = []
        for i in range(int(st.DURATION_S * st.XELA_HZ)):
            t = i / st.XELA_HZ
            sensors = []
            for pos, pos_phases in phases.items():
                taxels = _xela_multi(t, pos_phases, rng)
                sensors.append(
                    {
                        "message": i,
                        "time": 1_700_000_000.0 + t,
                        "model": "uSPa44",
                        "sensor_pos": pos,
                        "taxels": [{"x": x, "y": y, "z": z} for x, y, z in taxels],
                        "forces": [],
                    }
                )
            if gap and gap[0] <= t + EPS < gap[1]:
                continue  # dropped on the USB link: never reached the recorder
            ts = st.START_NS + round(t * st.SECOND)
            records.append((ts, 0, "/xServTopic", sens, {"sensors": sensors}))
        for i in range(int(st.DURATION_S * 10)):
            t = i / 10
            text = next((v for k, v in status_text.items() if abs(k - t) < EPS), f"tick {i}")
            ts = st.START_NS + round(t * st.SECOND) + 3_000_000
            records.append((ts, 1, "/robot/status", status, {"data": text}))
        for ts, _, topic, schema, msg in sorted(records, key=lambda r: (r[0], r[1])):
            writer.write_message(topic, schema, msg, log_time=ts, publish_time=ts)
        writer.finish()
    return path


if __name__ == "__main__":
    print(build_xela_idle())  # noqa: T201 -- CLI output
    print(build_papillarray_idle())  # noqa: T201
    for run in (1, 2, 3, 4):
        print(build_campaign_run(run))  # noqa: T201
