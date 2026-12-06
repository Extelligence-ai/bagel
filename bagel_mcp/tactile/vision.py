"""Per-frame contact and slip measurement for camera-based gels (GelSight Mini, DIGIT).

Deterministic heuristics only: difference against the unit's no-contact reference,
a per-pixel noise threshold, a morphological open, and Farneback dense optical flow
inside the contact region. Everything numeric comes from ``ModelConfig``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import cv2
import numpy as np

from bagel_mcp.tactile.calibration import Calibration, ema_update
from bagel_mcp.tactile.config import ModelConfig
from bagel_mcp.tactile.events import Hysteresis, RunFilter


def preprocess(gray: np.ndarray, config: ModelConfig) -> np.ndarray:
    """Grayscale frame -> float32, optionally Gaussian-blurred (as scored and calibrated)."""
    frame = gray.astype(np.float32)
    k = config.preprocess.blur_ksize
    return cv2.GaussianBlur(frame, (k, k), 0) if k else frame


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
        self.drift_updates = 0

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

    def _flow(self, gray: np.ndarray, mask: np.ndarray) -> tuple[float, float, float] | None:
        if self._previous is None or not mask.any():
            return None
        fb = self.config.slip.farneback
        flow = cv2.calcOpticalFlowFarneback(
            self._previous,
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

    def update(self, gray: np.ndarray) -> FrameMeasure:
        """Measure one grayscale uint8 frame."""
        self._check_shape(gray)
        frame = preprocess(gray, self.config)
        mask = self.contact_mask(frame)
        area = int(mask.sum())
        height, width = gray.shape
        score = area / float(width * height)
        state = self._hysteresis.update(score)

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
        )
