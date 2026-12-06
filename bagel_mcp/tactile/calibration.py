"""Per-unit no-contact baseline: compute it, store it by sensor_id, reuse it.

Shape-agnostic: a "frame" is any numpy array (H x W gray image for a camera gel, a
per-taxel vector later), so the same code computes and stores both. The baseline is
always kept as lossless ``.npy`` arrays; vision sensors additionally get a PNG of the
reference for people to look at.
"""

from __future__ import annotations

import hashlib
import json
import logging
import pathlib
import re
import time
from dataclasses import asdict, dataclass, field

import numpy as np

_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")
_SEARCH_ELEMENTS = 16_384


@dataclass
class Calibration:
    """A unit's baseline and its provenance (one row of ``tactile_calibration``)."""

    sensor_id: str
    sensor_model: str
    sensor_kind: str
    created_at_ns: int
    n_reference_frames: int
    method: str
    global_noise_sigma: float
    reference: np.ndarray
    noise_sigma: np.ndarray
    reference_frame_path: str | None = None
    reference_array_path: str = ""
    noise_sigma_path: str = ""
    # Settings the arrays depend on (preprocessing, noise floor); checked on reuse.
    settings: dict = field(default_factory=dict)

    def row(self) -> dict:
        """Return the table row (paths, not arrays)."""
        row = asdict(self)
        row.pop("reference")
        row.pop("noise_sigma")
        row.pop("settings")
        return row


def baseline(frames: np.ndarray, sigma_floor: float) -> tuple[np.ndarray, np.ndarray, float]:
    """Per-element median and std over axis 0, plus the scalar global noise sigma.

    The per-element std is clamped up to ``sigma_floor``: a perfectly still pixel
    (std 0) would otherwise turn any one-level flicker into "contact".
    ``global_noise_sigma`` is the median of the unclamped std (what the sensor does).
    """
    if frames.ndim < 2 or frames.shape[0] == 0:  # noqa: PLR2004 -- a stack of >=1-D frames
        raise ValueError("need a non-empty stack of frames")
    stack = frames.astype(np.float32)
    reference = np.median(stack, axis=0).astype(np.float32)
    std = stack.std(axis=0).astype(np.float32)
    return reference, np.maximum(std, np.float32(sigma_floor)), float(np.median(std))


def lowest_variance_window(frames: np.ndarray, n: int) -> int:
    """Start index of the ``n`` consecutive frames with the least temporal variance.

    Variance is the mean over elements of the per-element temporal variance, computed
    with running sums so the search is O(len(frames)). With fewer than ``n`` frames the
    whole stack (start 0) is the only window. Ties go to the earliest window. The
    score uses at most ``_SEARCH_ELEMENTS`` evenly strided elements per frame, which
    ranks windows the same way at a fraction of the memory.
    """
    count = frames.shape[0]
    if count <= n:
        return 0
    flat = frames.reshape(count, -1)
    stride = max(1, flat.shape[1] // _SEARCH_ELEMENTS)
    flat = flat[:, ::stride].astype(np.float64)
    s1 = np.cumsum(np.vstack([np.zeros((1, flat.shape[1])), flat]), axis=0)
    s2 = np.cumsum(np.vstack([np.zeros((1, flat.shape[1])), flat * flat]), axis=0)
    best_start, best_score = 0, np.inf
    for start in range(count - n + 1):
        total = s1[start + n] - s1[start]
        total_sq = s2[start + n] - s2[start]
        score = float(np.mean(total_sq / n - (total / n) ** 2))
        if score < best_score - 1e-9:
            best_start, best_score = start, score
    return best_start


class CalibrationStore:
    """Calibrations on disk, one directory per sensor_id, reused across runs."""

    def __init__(self, root: str | pathlib.Path) -> None:
        """Use ``root`` as the store directory (created on first save)."""
        self.root = pathlib.Path(root)

    def directory(self, sensor_id: str) -> pathlib.Path:
        """Return the directory holding one unit's calibration.

        A readable prefix plus a hash of the complete id: ids that sanitize alike
        (``a/b``, ``a_b``) get different directories, and no id (``..``, ``/x``) can
        name a path outside the store.
        """
        digest = hashlib.sha256(sensor_id.encode("utf-8")).hexdigest()[:16]
        prefix = _SAFE_ID.sub("_", sensor_id).strip(".")[:48] or "sensor"
        return self.root / f"{prefix}-{digest}"

    def load(self, sensor_id: str) -> Calibration | None:
        """Return the stored calibration for ``sensor_id``, or None."""
        directory = self.directory(sensor_id)
        meta_file = directory / "calibration.json"
        if not meta_file.exists():
            return None
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if meta.get("sensor_id") != sensor_id:
            return None  # two ids sanitized to the same directory: never reuse another's
        meta["reference"] = np.load(directory / "reference.npy")
        meta["noise_sigma"] = np.load(directory / "noise_sigma.npy")
        return Calibration(**meta)

    def save(self, calibration: Calibration) -> Calibration:
        """Write arrays (and a PNG for 2-D vision baselines) and the metadata JSON."""
        directory = self.directory(calibration.sensor_id)
        directory.mkdir(parents=True, exist_ok=True)
        np.save(directory / "reference.npy", calibration.reference)
        np.save(directory / "noise_sigma.npy", calibration.noise_sigma)
        calibration.reference_array_path = str(directory / "reference.npy")
        calibration.noise_sigma_path = str(directory / "noise_sigma.npy")
        calibration.reference_frame_path = None
        if calibration.sensor_kind == "vision" and calibration.reference.ndim == 2:  # noqa: PLR2004 -- an image
            import cv2  # the tactile extra; only vision sensors reach this

            png = directory / "reference.png"
            cv2.imwrite(str(png), np.clip(calibration.reference, 0, 255).astype(np.uint8))
            calibration.reference_frame_path = str(png)
        meta = {**calibration.row(), "settings": calibration.settings}
        (directory / "calibration.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        logging.info(
            "Saved tactile calibration for %s (%s, %d frames, sigma %.3f) to %s",
            calibration.sensor_id,
            calibration.method,
            calibration.n_reference_frames,
            calibration.global_noise_sigma,
            directory,
        )
        return calibration


def calibrate(  # noqa: PLR0913
    frames: np.ndarray,
    *,
    sensor_id: str,
    sensor_model: str,
    sensor_kind: str,
    method: str,
    n_reference_frames: int,
    sigma_floor: float,
) -> Calibration:
    """Build a calibration from the frames of the search window.

    ``median_first_n`` uses the first N frames (the caller asserts the stream starts
    idle); ``lowest_variance_window`` picks the stillest N consecutive frames.
    """
    if method == "median_first_n":
        start = 0
    elif method == "lowest_variance_window":
        start = lowest_variance_window(frames, n_reference_frames)
    else:
        raise ValueError(f"Unknown calibration method {method!r}")
    window = frames[start : start + n_reference_frames]
    reference, sigma, global_sigma = baseline(window, sigma_floor)
    return Calibration(
        sensor_id=sensor_id,
        sensor_model=sensor_model,
        sensor_kind=sensor_kind,
        created_at_ns=time.time_ns(),
        n_reference_frames=int(window.shape[0]),
        method=method,
        global_noise_sigma=global_sigma,
        reference=reference,
        noise_sigma=sigma,
    )


def ema_update(reference: np.ndarray, frame: np.ndarray, alpha: float) -> np.ndarray:
    """Drift compensation: ``(1 - alpha) * reference + alpha * frame``."""
    return ((1.0 - alpha) * reference + alpha * frame.astype(np.float32)).astype(np.float32)
