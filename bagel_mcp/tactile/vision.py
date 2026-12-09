"""Per-frame contact and slip measurement for camera-based gels (GelSight Mini, DIGIT).

Deterministic heuristics only: difference against a no-contact reference, a
per-pixel noise threshold, a morphological open, and Farneback dense optical flow
inside the contact region. Everything numeric comes from ``ModelConfig``.

With ``baseline.mode: time_local`` the reference is local in time: the unit's stored
reference only starts the run. A temporal-difference (motion) cue marks press and
release onsets; once the gel has been quiet and idle for ``quiet_seconds`` after a
motion episode, the reference is re-taken as the median of those quiet frames. A
static reference only holds for seconds on handheld or outdoor gels (light and gel
relaxation drift), which is what kept contact on for whole recordings.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass

import cv2
import numpy as np

from bagel_mcp.tactile.calibration import Calibration, ema_update
from bagel_mcp.tactile.config import ModelConfig
from bagel_mcp.tactile.events import Hysteresis, RunFilter


def preprocess(gray: np.ndarray, config: ModelConfig) -> np.ndarray:
    """Grayscale frame -> float32 as scored and calibrated.

    Optionally Gaussian-blurred (pixel noise), then optionally high-passed: minus a
    wide Gaussian of itself (``highpass_sigma``), which removes the slow brightness
    gradients that ambient light through the gel adds and keeps local deformation.
    """
    frame = gray.astype(np.float32)
    k = config.preprocess.blur_ksize
    if k:
        frame = cv2.GaussianBlur(frame, (k, k), 0)
    sigma = config.preprocess.highpass_sigma
    if sigma:
        frame = frame - cv2.GaussianBlur(frame, (0, 0), sigma)
    return frame


@dataclass
class FrameMeasure:
    """The per-frame detector outputs that become ``tactile_frames`` columns."""

    contact_score: float
    contact_state: bool
    contact_area_px: int
    centroid_x: float | None
    centroid_y: float | None
    flow_mag_mean: float | None
    shear_x: float | None
    shear_y: float | None
    slip_flag: bool
    motion_score: float | None = None


def _score(mask: np.ndarray) -> float:
    """Contact score: active pixels over all pixels."""
    height, width = mask.shape
    return int(mask.sum()) / float(width * height)


class VisionDetector:
    """Stateful detector for one unit; feed frames in time order."""

    def __init__(self, config: ModelConfig, calibration: Calibration) -> None:
        """Bind thresholds and the unit's baseline."""
        self.config = config
        self.calibration = calibration
        self._reference = calibration.reference.astype(np.float32)
        self._threshold = (config.contact.k_sigma * calibration.noise_sigma).astype(np.float32)
        k = config.contact.open_ksize
        self._kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)) if k else None
        self._hysteresis = Hysteresis(
            config.contact.on_thresh,
            config.contact.off_thresh,
            config.contact.m_on,
            config.contact.m_off,
        )
        self._slip = RunFilter(config.slip.m_slip)
        self._previous: np.ndarray | None = None
        self.last_mask: np.ndarray | None = None
        self.drift_updates = 0
        self.rereferences = 0
        self.restores = 0
        # The reference replaced by the latest re-reference, kept until a contact starts.
        self._prior_reference: np.ndarray | None = None
        baseline = config.baseline
        self._time_local = baseline is not None and baseline.mode == "time_local"
        if self._time_local:
            self._local = _LocalBaseline(config, calibration.noise_sigma, self._reference.shape)

    def _check_shape(self, gray: np.ndarray) -> None:
        if gray.shape != self._reference.shape:
            raise ValueError(
                f"Frame size {gray.shape[1]}x{gray.shape[0]} of sensor "
                f"{self.calibration.sensor_id!r} does not match its stored calibration "
                f"({self._reference.shape[1]}x{self._reference.shape[0]}); rerun with "
                "recalibrate: true"
            )

    def contact_mask(self, frame: np.ndarray) -> np.ndarray:
        """Active-pixel mask (uint8 0/1) after the morphological open."""
        mask = (np.abs(frame - self._reference) > self._threshold).astype(np.uint8)
        if self._kernel is not None:
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._kernel)
        return mask

    def _flow(
        self, gray: np.ndarray, mask: np.ndarray, previous: np.ndarray | None = None
    ) -> tuple[float, float, float] | None:
        """Return the mean flow (magnitude, x, y) inside ``mask``, or None.

        From ``previous`` (default: the last frame fed) to ``gray``; None without a
        previous frame or with an empty mask.
        """
        previous = self._previous if previous is None else previous
        if previous is None or not mask.any():
            return None
        fb = self.config.slip.farneback
        flow = cv2.calcOpticalFlowFarneback(
            previous,
            gray,
            None,
            fb.pyr_scale,
            fb.levels,
            fb.winsize,
            fb.iterations,
            fb.poly_n,
            fb.poly_sigma,
            0,
        )
        vectors = flow[mask.astype(bool)]
        magnitude = np.linalg.norm(vectors, axis=1)
        return float(magnitude.mean()), float(vectors[:, 0].mean()), float(vectors[:, 1].mean())

    def update(self, gray: np.ndarray, timestamp_ns: int | None = None) -> FrameMeasure:
        """Measure one grayscale uint8 frame (``timestamp_ns`` needed for time_local)."""
        self._check_shape(gray)
        frame = preprocess(gray, self.config)
        mask = self.contact_mask(frame)
        motion = None
        if self._time_local:
            state, mask, motion = self._contact_time_local(frame, mask, timestamp_ns)
        else:
            state = self._hysteresis.update(_score(mask))
        self.last_mask = mask  # the mask this frame was scored with (after any restore)
        area = int(mask.sum())
        score = _score(mask)

        centroid_x = centroid_y = None
        if area:
            moments = cv2.moments(mask, binaryImage=True)
            centroid_x = float(moments["m10"] / moments["m00"])
            centroid_y = float(moments["m01"] / moments["m00"])

        flow_mag = shear_x = shear_y = None
        slip = False
        if state:
            measured = self._flow(gray, mask)
            if measured is not None:
                flow_mag, shear_x, shear_y = measured
            slip = self._slip.update(
                flow_mag is not None and flow_mag > self.config.slip.slip_thresh
            )
        else:
            self._slip.update(False)
            self._idle(frame, mask, score)

        self._previous = gray
        return FrameMeasure(
            contact_score=score,
            contact_state=state,
            contact_area_px=area,
            centroid_x=centroid_x,
            centroid_y=centroid_y,
            flow_mag_mean=flow_mag,
            shear_x=shear_x,
            shear_y=shear_y,
            slip_flag=slip,
            motion_score=motion,
        )

    def _contact_time_local(
        self, frame: np.ndarray, mask: np.ndarray, timestamp_ns: int | None
    ) -> tuple[bool, np.ndarray, float]:
        """Contact state under ``baseline.mode: time_local``: (state, mask, motion score).

        Motion cue first; a frame that would start a contact may undo the latest
        re-reference (:meth:`_restore_prior`), and is then scored against the restored
        reference. The hysteresis sees the gated score (:meth:`_LocalBaseline.gate`).
        """
        if timestamp_ns is None:
            raise ValueError("baseline mode time_local needs each frame's timestamp_ns")
        now = int(timestamp_ns)
        motion = self._local.motion(frame, now, self._kernel)
        if not self._hysteresis.state and _score(mask) > self.config.contact.on_thresh:
            restored = self._restore_prior(frame)
            if restored is not None:
                mask = restored
        score = _score(mask)
        gated = self._local.gate(score, motion, now, self._hysteresis.state)
        state = self._hysteresis.update(gated)
        if state:
            self._prior_reference = None  # a real contact: keep the current reference
        self._local.after(score, state, mask)
        return state, mask, motion

    def _idle(self, frame: np.ndarray, mask: np.ndarray, score: float) -> None:
        """Out of contact: the time-local re-reference / drift, or the static drift EMA."""
        if self._time_local:
            self._idle_time_local(frame, mask)
            return
        drift = self.config.drift
        if drift.enabled and score < self.config.contact.off_thresh:
            self._reference = ema_update(self._reference, frame, drift.alpha)
            self.drift_updates += 1
            logging.info(
                "Tactile drift update #%d for %s (alpha %.4f)",
                self.drift_updates,
                self.calibration.sensor_id,
                drift.alpha,
            )

    def _restore_prior(self, frame: np.ndarray) -> np.ndarray | None:
        """Undo the latest re-reference if this frame matches the reference it replaced.

        A light residual press can pass the touch guard and become the reference; its
        later lift then differs from that reference everywhere it was pressed and would
        start a contact that never ends. A frame that scores as contact against the
        current reference but as idle (below ``off_thresh``) against the one it replaced
        is that lift: the previous reference is restored and the frame scored against
        it. Returns the frame's mask against the restored reference, or None.
        """
        prior = self._prior_reference
        if prior is None:
            return None
        mask = (np.abs(frame - prior) > self._threshold).astype(np.uint8)
        if self._kernel is not None:
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._kernel)
        if mask.mean() >= self.config.contact.off_thresh:
            return None
        self._reference, self._prior_reference = prior, None
        self.restores += 1
        logging.info(
            "Tactile re-reference #%d of %s undone: the gel matches the reference it replaced "
            "(a light press had been taken as idle)",
            self.rereferences,
            self.calibration.sensor_id,
        )
        return mask

    def _idle_time_local(self, frame: np.ndarray, mask: np.ndarray) -> None:
        """On quiet idle frames: re-reference after a motion episode, else EMA drift.

        Both are skipped while the gel is still pressed where the last contact was (see
        :meth:`_LocalBaseline.guarded`): a gel the release rule let go of while still
        partly pressed must not become the reference (its lift would then read as a
        contact), but drift spread over the whole gel must not block re-referencing.
        """
        local = self._local
        if not local.quiet or local.guarded(mask):
            return
        fresh = local.take_reference()
        if fresh is not None:
            self._prior_reference, self._reference = self._reference, fresh
            self.rereferences += 1
            logging.info(
                "Tactile re-reference #%d for %s (median of %d quiet idle frames)",
                self.rereferences,
                self.calibration.sensor_id,
                local.last_reference_frames,
            )
        elif self.config.drift.enabled:
            self._reference = ema_update(self._reference, frame, self.config.drift.alpha)
            self.drift_updates += 1
            logging.info(
                "Tactile drift update #%d for %s (alpha %.4f)",
                self.drift_updates,
                self.calibration.sensor_id,
                self.config.drift.alpha,
            )


class _LocalBaseline:
    """Motion cue and quiet-idle bookkeeping for ``baseline.mode: time_local``.

    Pure bookkeeping on per-frame scalars plus a short buffer of quiet frames; the
    contact score itself and the hysteresis stay in :class:`VisionDetector`.
    """

    def __init__(self, config: ModelConfig, noise_sigma: np.ndarray, shape: tuple) -> None:
        motion, baseline = config.motion, config.baseline
        if motion is None or baseline is None:  # guaranteed by ModelConfig
            raise ValueError("time_local needs motion and baseline blocks")
        self.motion_cfg, self.cfg = motion, baseline
        self._threshold = (motion.k_sigma * noise_sigma).astype(np.float32)
        height, width = shape
        dy, dx = round(motion.border_frac * height), round(motion.border_frac * width)
        self._area = (slice(dy, height - dy), slice(dx, width - dx))
        # (t, frame) over the lag window; bounded so stalled stamps cannot grow it.
        self._history: deque[tuple[int, np.ndarray]] = deque(maxlen=motion.max_lag_frames + 1)
        self._current: np.ndarray | None = None
        self._quiet_frames: deque[np.ndarray] = deque(maxlen=config.calibration.n_reference_frames)
        self._quiet_since: int | None = None  # quiet run, in or out of contact (release)
        self._idle_quiet_since: int | None = None  # quiet run out of contact (re-reference)
        self._last_onset: int | None = None
        self._now = 0
        self._motion_since_reference = False  # a motion episode since the last reference
        self._touch_peak = 0.0  # peak score of the contact in progress
        self._peak_mask: np.ndarray | None = None  # active mask at that peak
        self._region: np.ndarray | None = None  # the last contact's region (bool)
        self.quiet = False
        self.last_reference_frames = 0

    def motion(self, frame: np.ndarray, now: int, kernel: np.ndarray | None) -> float:
        """Moved-pixel fraction of the gel area against the frame ``lag_seconds`` earlier.

        A lag of a few frames (not one) lets a slow press, such as a gripper closing,
        clear the per-pixel noise threshold. Before ``lag_seconds`` of frames exist,
        the oldest frame stands in (0 on the first frame).
        """
        self._current = frame
        history = self._history
        history.append((now, frame))
        lag = self.motion_cfg.lag_seconds * 1e9
        while len(history) > 1 and now - history[1][0] >= lag:
            history.popleft()
        previous = history[0][1]
        if previous is frame:
            return 0.0
        area = self._area
        moved = (np.abs(frame[area] - previous[area]) > self._threshold[area]).astype(np.uint8)
        if kernel is not None:
            moved = cv2.morphologyEx(moved, cv2.MORPH_OPEN, kernel)
        return float(moved.mean()) if moved.size else 0.0

    def gate(self, score: float, motion: float, now: int, in_contact: bool) -> float:
        """Return the score the hysteresis sees for this frame.

        Out of contact: the score only within ``onset_seconds`` of a motion onset (a
        drifting but still gel cannot start a contact), else 0. In contact: 0 once the
        gel has been quiet for ``release_quiet_seconds`` and the score has fallen
        below ``release_ratio`` of the touch's peak (the release's motion has
        stopped and the imprint is mostly gone, even though drift keeps the score
        above ``off_thresh``), else the score.
        """
        self._now = now
        if motion > self.motion_cfg.onset_thresh:
            self._last_onset = now
            self._motion_since_reference = True
        self.quiet = motion < self.motion_cfg.quiet_thresh
        if self.quiet:
            if self._quiet_since is None:
                self._quiet_since = now
        else:
            self._quiet_since = None
            self._reset_idle_quiet()
        if not in_contact:
            recent = self._last_onset is not None and (
                now - self._last_onset <= self.cfg.onset_seconds * 1e9
            )
            return score if recent else 0.0
        self._touch_peak = max(self._touch_peak, score)
        released = (
            self._quiet_for() >= self.cfg.release_quiet_seconds * 1e9
            and score < self.cfg.release_ratio * self._touch_peak
        )
        return 0.0 if released else score

    def after(self, score: float, state: bool, mask: np.ndarray) -> None:
        """Record the frame once the hysteresis has decided ``state``."""
        if state:
            if score >= self._touch_peak:
                self._touch_peak, self._peak_mask = score, mask.astype(bool)
        elif self._touch_peak > 0.0:  # the contact just ended
            region = self._peak_mask
            too_wide = region is None or region.mean() > self.cfg.guard_max_region_frac
            self._region = None if too_wide else region
            self._touch_peak, self._peak_mask = 0.0, None
            # The release's own motion is not an onset: the gel's residual imprint
            # right after a release would otherwise start a new contact at once.
            self._last_onset = None
        if state or self.guarded(mask):
            # Only frames out of contact, and not at the last touch's level, may become
            # a reference: a partly pressed gel held still must not be buffered.
            self._reset_idle_quiet()
        elif self.quiet and self._current is not None:
            if self._idle_quiet_since is None:
                self._idle_quiet_since = self._now
            self._quiet_frames.append(self._current)

    def _reset_idle_quiet(self) -> None:
        self._idle_quiet_since = None
        self._quiet_frames.clear()

    def _quiet_for(self) -> float:
        return -1.0 if self._quiet_since is None else float(self._now - self._quiet_since)

    def guarded(self, mask: np.ndarray) -> bool:
        """Whether the gel is still pressed where the last contact was.

        Judged only inside the last contact's region (its active mask at the peak):
        the active fraction there minus the active fraction elsewhere must stay below
        ``touch_guard_ratio``. A partly pressed gel is active inside the region and not
        outside it; drift after a release is spread over the whole gel, raising both,
        so it does not block re-referencing. A region wider than
        ``guard_max_region_frac`` of the frame cannot tell the two apart and is not used.
        """
        region = self._region
        if region is None:
            return False
        active = mask.astype(bool)
        inside = float(active[region].mean())
        outside = float(active[~region].mean()) if (~region).any() else 0.0
        return inside - outside >= self.cfg.touch_guard_ratio

    def take_reference(self) -> np.ndarray | None:
        """Return a fresh reference after quiet_seconds of quiet idle following motion, or None."""
        if not self._motion_since_reference or not self._quiet_frames:
            return None
        since = self._idle_quiet_since
        if since is None or self._now - since < self.cfg.quiet_seconds * 1e9:
            return None
        self._motion_since_reference = False
        self._region = None  # the new reference already reflects the last contact's spot
        self.last_reference_frames = len(self._quiet_frames)
        return np.median(np.stack(self._quiet_frames), axis=0).astype(np.float32)
