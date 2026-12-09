"""Per-frame contact and slip measurement for taxel sensors (no images, no OpenCV).

- Baseline: per-taxel median and std over an idle window (``calibration.calibrate``
  on an ``N x n_taxels x 3`` stack), so each taxel has its own reference and noise.
- Active taxel: ``|z - baseline_z| > k_sigma * sigma_z``. ``contact_score`` is the
  active fraction, fed to the same :class:`~bagel_mcp.tactile.events.Hysteresis` as
  the camera path.
- Slip: the rate of change of the mean baseline-subtracted shear (x, y) over the
  currently active taxels, between this frame and the one ``window_frames`` earlier,
  in signal units per second; flagged inside contact when above ``rate_thresh`` for
  ``m_slip`` consecutive frames.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np

from bagel_mcp.tactile.calibration import Calibration
from bagel_mcp.tactile.config import TaxelModelConfig
from bagel_mcp.tactile.events import Hysteresis, RunFilter

SECOND_NS = 1_000_000_000


@dataclass(frozen=True)
class TaxelMeasurement:
    """Per-frame scalars of one taxel sensor."""

    n_taxels: int
    normal_force_sum: float
    normal_force_max: float
    shear_x_mean: float | None
    shear_y_mean: float | None
    shear_rate: float | None
    contact_score: float
    contact_state: bool
    contact_taxels: int
    slip_flag: bool


class TaxelDetector:
    """Causal detector for one taxel unit; feed frames in time order."""

    def __init__(self, config: TaxelModelConfig, calibration: Calibration) -> None:
        """Use ``calibration``'s ``n_taxels x 3`` reference and noise."""
        expected_ndim = 2
        if calibration.reference.ndim != expected_ndim or calibration.reference.shape[1] != 3:  # noqa: PLR2004 -- x, y, z
            raise ValueError(
                f"calibration of {calibration.sensor_id!r} has shape "
                f"{calibration.reference.shape}, expected (n_taxels, 3)"
            )
        self.config = config
        self.reference = calibration.reference.astype(np.float32)
        self.threshold = config.contact.k_sigma * calibration.noise_sigma[:, 2].astype(np.float32)
        contact = config.contact
        self._hysteresis = Hysteresis(
            contact.on_thresh, contact.off_thresh, contact.m_on, contact.m_off
        )
        self._slip = RunFilter(config.slip.m_slip)
        # (stamp, log time, shear, whether the stamp failed to advance) per frame.
        self._history: deque[tuple[int, int | None, np.ndarray, bool]] = deque(
            maxlen=config.slip.window_frames
        )
        self._newest_ns: int | None = None

    @property
    def n_taxels(self) -> int:
        """Taxels per frame, from the calibration."""
        return int(self.reference.shape[0])

    def update(
        self, values: np.ndarray, timestamp_ns: int, log_time_ns: int | None = None
    ) -> TaxelMeasurement:
        """Measure one frame (``n_taxels x 3``).

        The shear rate's dt is the ``timestamp_ns`` difference, unless a stamp in
        the window did not advance (it repeated or went back, too briefly for the run
        to switch to log time): then the stamps shrink or stretch dt, splitting a
        slip, and the ``log_time_ns`` difference is used instead.
        """
        if values.shape != self.reference.shape:
            raise ValueError(
                f"frame has {values.shape[0]} taxels, the calibration {self.n_taxels}; "
                "the taxel count must not change within a sensor (rerun with recalibrate: "
                "true if the unit was swapped)"
            )
        deviation = values.astype(np.float32) - self.reference
        normal = np.abs(deviation[:, 2])
        active = normal > self.threshold
        n_active = int(active.sum())
        score = n_active / self.n_taxels
        state = self._hysteresis.update(score)

        advanced = self._newest_ns is None or timestamp_ns > self._newest_ns
        if advanced:
            self._newest_ns = timestamp_ns
        shear_now = deviation[:, :2]
        shear_x = shear_y = rate = None
        if n_active:
            mean_now = shear_now[active].mean(axis=0)
            shear_x, shear_y = float(mean_now[0]), float(mean_now[1])
            # The history holds the previous window_frames frames, so its oldest entry
            # is exactly window_frames frames before this one.
            if len(self._history) == self._history.maxlen:
                old_ns, old_log_ns, old_shear, _ = self._history[0]
                dt = (timestamp_ns - old_ns) / SECOND_NS
                stalled = not advanced or any(entry[3] for entry in self._history)
                if stalled and log_time_ns is not None and old_log_ns is not None:
                    dt = (log_time_ns - old_log_ns) / SECOND_NS
                if dt > 0:
                    change = mean_now - old_shear[active].mean(axis=0)
                    rate = float(np.hypot(change[0], change[1]) / dt)
        self._history.append((timestamp_ns, log_time_ns, shear_now, not advanced))
        slipping = self._slip.update(
            state and rate is not None and rate > self.config.slip.rate_thresh
        )
        return TaxelMeasurement(
            n_taxels=self.n_taxels,
            normal_force_sum=float(normal.sum()),
            normal_force_max=float(normal.max()),
            shear_x_mean=shear_x,
            shear_y_mean=shear_y,
            shear_rate=rate,
            contact_score=float(score),
            contact_state=state,
            contact_taxels=n_active,
            slip_flag=bool(state and slipping),
        )


def release_windows(
    contact_state: list[bool], normal_sum: list[float], window_frames: int, m_off: int
) -> list[tuple[int, int]]:
    """Frames of each contact's release, where shear change is unloading, not slip.

    For every contact run that ends inside the stream: the ``m_off`` frames whose
    sub-threshold scores ended it, extended back over the stretch where the normal
    load is falling (``normal_sum`` below its value ``window_frames`` earlier), so the
    whole lift-off is covered. Returns inclusive (first, last) frame indices, all
    inside the contact run. Not causal: it needs to see the contact end.
    """
    windows: list[tuple[int, int]] = []
    n = len(contact_state)
    i = 0
    while i < n:
        if not contact_state[i]:
            i += 1
            continue
        first = i
        while i < n and contact_state[i]:
            i += 1
        last = i - 1  # last frame in contact
        if i >= n:
            break  # contact still open at the end of the stream: no release
        start = max(first, i - m_off + 1)  # the m_off sub-threshold frames
        while (
            start - 1 - window_frames >= first
            and normal_sum[start - 1] < normal_sum[start - 1 - window_frames]
        ):
            start -= 1
        windows.append((start, last))
    return windows
