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


def _taxels():  # noqa: ANN202 -- the module only exists with the tactile fixtures
    sys.path.insert(0, str(ROOT))
    from test.tactile import synthetic_taxels

    return synthetic_taxels


def build_xela_idle(path: pathlib.Path = XELA_B) -> pathlib.Path:
    """Two idle XELA sensors (``sensor_pos`` 1 and 2), as in the XELA fixture."""
    st = _taxels()
    idle = st.Phase(NEVER, NEVER, NEVER, NEVER, NEVER, NEVER)
    saved = st.XELA_PHASES
    st.XELA_PHASES = {1: idle, 2: idle}
    try:
        return st.build_xela(path)
    finally:
        st.XELA_PHASES = saved


def build_papillarray_idle(path: pathlib.Path = PAPILLARRAY_B) -> pathlib.Path:
    """One idle PapillArray (ROS 2 layout), as in the PapillArray ROS 2 fixture."""
    st = _taxels()
    idle = st.Phase(NEVER, NEVER, NEVER, NEVER, NEVER, NEVER)
    saved = st.PAPILLARRAY_PHASE
    st.PAPILLARRAY_PHASE = idle
    try:
        return st.build_papillarray_ros2(path)
    finally:
        st.PAPILLARRAY_PHASE = saved


if __name__ == "__main__":
    print(build_xela_idle())  # noqa: T201 -- CLI output
    print(build_papillarray_idle())  # noqa: T201
