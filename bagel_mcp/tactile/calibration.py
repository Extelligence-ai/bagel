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
import os
import pathlib
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field

import filelock
import numpy as np
import pyarrow as pa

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
    # Index of the first reference frame within the unit's stream (a diagnostic: lets a
    # reviewer check the reference window against known idle or touched frames).
    window_start_index: int | None = None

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


def lowest_variance_window(frames: np.ndarray, n: int, tolerance: float = 0.0) -> int:
    """Start index of the ``n`` consecutive frames with the least temporal variance.

    Variance is the mean over elements of the per-element temporal variance, computed
    with running sums so the search is O(len(frames)). With fewer than ``n`` frames the
    whole stack (start 0) is the only window. The earliest window whose score is within
    ``tolerance`` (relative) of the least wins, so ties go to the earliest window. The
    score uses at most ``_SEARCH_ELEMENTS`` evenly strided elements per frame, which
    ranks windows the same way at a fraction of the memory.

    A ``tolerance`` above zero makes the choice robust to sensor noise when two still
    stretches are equally still: an idle start and a steady press read the same, and
    the earlier one (the stream's idle start) is the baseline.
    """
    count = frames.shape[0]
    if count <= n:
        return 0
    flat = frames.reshape(count, -1)
    stride = max(1, flat.shape[1] // _SEARCH_ELEMENTS)
    flat = flat[:, ::stride].astype(np.float64)
    s1 = np.cumsum(np.vstack([np.zeros((1, flat.shape[1])), flat]), axis=0)
    s2 = np.cumsum(np.vstack([np.zeros((1, flat.shape[1])), flat * flat]), axis=0)
    total = s1[n:] - s1[:-n]
    total_sq = s2[n:] - s2[:-n]
    # Running sums can leave a constant element's variance a hair below zero; clamped,
    # so a relative tolerance on the least score never falls below every score.
    scores = np.maximum(np.mean(total_sq / n - (total / n) ** 2, axis=1), 0.0)
    limit = float(scores.min()) * (1.0 + tolerance) + 1e-9
    return int(np.flatnonzero(scores <= limit)[0])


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

    def _lock(self, sensor_id: str) -> filelock.FileLock:
        self.root.mkdir(parents=True, exist_ok=True)
        return filelock.FileLock(str(self.directory(sensor_id)) + ".lock")

    def load(self, sensor_id: str) -> Calibration | None:
        """Return the stored calibration for ``sensor_id``, or None.

        The existence check happens under the per-unit lock: ``save`` briefly removes
        the unit's directory while swapping in a new one, and a check outside the lock
        could see that gap and report "no calibration".
        """
        with self._lock(sensor_id):
            return self.read(sensor_id)

    def read(self, sensor_id: str) -> Calibration | None:
        """Read a consistent stored calibration without the lock, creating no file.

        For the dry run, which must not write (a lock file is a write). ``save``
        replaces a unit's directory by renames, so a reader that opens the files by
        path could mix generations (old metadata, new arrays). Instead every file is
        opened relative to one directory descriptor taken at the start: a rename
        swap can't change what that descriptor points at, so the three files always
        come from the same generation. If that generation is deleted mid-read, or
        the swap's brief gap is hit, the read starts over (a few times). Where the
        OS lacks ``dir_fd`` support, metadata is re-read after the arrays and the
        read retried if it changed. Returns None when nothing is stored. Real runs
        use ``load``.
        """
        directory = self.directory(sensor_id)
        for _ in range(_READ_ATTEMPTS):
            try:
                calibration = (
                    _read_by_dir_fd(directory)
                    if os.open in os.supports_dir_fd
                    else _read_checked(directory)
                )
            except FileNotFoundError:
                if not directory.exists() and not self._swap_in_progress(directory):
                    return None  # nothing stored
                time.sleep(_READ_RETRY_SECONDS)  # mid-swap or generation deleted
                continue
            if calibration is None:
                time.sleep(_READ_RETRY_SECONDS)  # metadata changed during the read
                continue
            if calibration.sensor_id != sensor_id:
                return None  # never reuse another unit's baseline
            return calibration
        return None

    @staticmethod
    def _swap_in_progress(directory: pathlib.Path) -> bool:
        return any(directory.parent.glob(f".retired-{directory.name}-*"))

    def save(self, calibration: Calibration) -> Calibration:
        """Write arrays (and a PNG for 2-D vision baselines) and the metadata JSON.

        Atomic per unit: files go to a temporary directory that then replaces the
        unit's directory, under a lock, so concurrent runs or a crash mid-save never
        leave arrays and metadata from different calibrations side by side. Recorded
        paths are relative to the store root.
        """
        final = self.directory(calibration.sensor_id)
        with self._lock(calibration.sensor_id):
            staging = pathlib.Path(tempfile.mkdtemp(prefix=".staging-", dir=self.root))
            try:
                np.save(staging / "reference.npy", calibration.reference)
                np.save(staging / "noise_sigma.npy", calibration.noise_sigma)
                calibration.reference_array_path = f"{final.name}/reference.npy"
                calibration.noise_sigma_path = f"{final.name}/noise_sigma.npy"
                calibration.reference_frame_path = None
                if calibration.sensor_kind == "vision" and calibration.reference.ndim == 2:  # noqa: PLR2004 -- an image
                    import cv2  # the tactile extra; only vision sensors reach this

                    reference = _viewable(calibration.reference)
                    cv2.imwrite(str(staging / "reference.png"), reference)
                    calibration.reference_frame_path = f"{final.name}/reference.png"
                meta = {**calibration.row(), "settings": calibration.settings}
                (staging / "calibration.json").write_text(
                    json.dumps(meta, indent=2), encoding="utf-8"
                )
                retired = None
                if final.exists():
                    retired = final.with_name(f".retired-{final.name}-{uuid.uuid4().hex}")
                    final.rename(retired)
                staging.rename(final)
                if retired is not None:
                    shutil.rmtree(retired, ignore_errors=True)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
        logging.info(
            "Saved tactile calibration for %s (%s, %d frames, sigma %.3f) to %s",
            calibration.sensor_id,
            calibration.method,
            calibration.n_reference_frames,
            calibration.global_noise_sigma,
            final,
        )
        return calibration


def _viewable(reference: np.ndarray) -> np.ndarray:
    """Return the reference as 8-bit gray for people (a high-passed one stretched to 0-255)."""
    if reference.min() >= 0 and reference.max() <= 255:  # noqa: PLR2004 -- 8-bit range
        return reference.astype(np.uint8)
    low, high = float(reference.min()), float(reference.max())
    scaled = (reference - low) * (255.0 / max(high - low, 1e-6))
    return np.clip(scaled, 0, 255).astype(np.uint8)


_READ_ATTEMPTS = 5
_READ_RETRY_SECONDS = 0.05


def _calibration_from(meta: dict, reference: np.ndarray, noise: np.ndarray) -> Calibration:
    return Calibration(**{**meta, "reference": reference, "noise_sigma": noise})


def _read_by_dir_fd(directory: pathlib.Path) -> Calibration:
    """Read all three files through one directory descriptor (one generation)."""
    dir_fd = os.open(directory, os.O_RDONLY)
    try:

        def opened(name: str) -> object:
            return os.fdopen(os.open(name, os.O_RDONLY, dir_fd=dir_fd), "rb")

        with opened("calibration.json") as stream:
            meta = json.loads(stream.read().decode("utf-8"))
        with opened("reference.npy") as stream:
            reference = np.load(stream, allow_pickle=False)
        with opened("noise_sigma.npy") as stream:
            noise = np.load(stream, allow_pickle=False)
    finally:
        os.close(dir_fd)
    return _calibration_from(meta, reference, noise)


def _read_checked(directory: pathlib.Path) -> Calibration | None:
    """Read by path; None if the metadata changed while the arrays were read."""
    before = (directory / "calibration.json").read_bytes()
    reference = np.load(directory / "reference.npy", allow_pickle=False)
    noise = np.load(directory / "noise_sigma.npy", allow_pickle=False)
    if (directory / "calibration.json").read_bytes() != before:
        return None
    return _calibration_from(json.loads(before.decode("utf-8")), reference, noise)


def calibrate(  # noqa: PLR0913
    frames: np.ndarray,
    *,
    sensor_id: str,
    sensor_model: str,
    sensor_kind: str,
    method: str,
    n_reference_frames: int,
    sigma_floor: float,
    window_tolerance: float = 0.0,
) -> Calibration:
    """Build a calibration from the frames of the search window.

    ``median_first_n`` uses the first N frames (the caller asserts the stream starts
    idle); ``lowest_variance_window`` picks the earliest N consecutive frames whose
    variance is within ``window_tolerance`` of the least (0: the least).
    """
    if method == "median_first_n":
        start = 0
    elif method == "lowest_variance_window":
        start = lowest_variance_window(frames, n_reference_frames, window_tolerance)
    else:
        raise ValueError(f"Unknown calibration method {method!r}")
    window = frames[start : start + n_reference_frames]
    reference, sigma, global_sigma = baseline(window, sigma_floor)
    return Calibration(
        window_start_index=int(start),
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


CALIBRATION_DIRNAME = "tactile_calibration"


def calibration_store() -> CalibrationStore:
    """Where calibrations are stored by sensor_id (under the artifact directory).

    One store for every tactile task, vision and taxel: a sensor_id names one unit.
    """
    from bagel_mcp.settings import settings

    return CalibrationStore(pathlib.Path(settings.ARTIFACT_DIRECTORY) / CALIBRATION_DIRNAME)


def copy_beside(
    store: CalibrationStore,
    base_path: pathlib.Path,
    table: pa.Table,
    calibrations: dict[str, Calibration],
) -> tuple[list[pathlib.Path], pa.Table]:
    """Write each unit's reference files next to an output; point the table at them.

    Written from ``calibrations``, the calibrations the analysis detected against
    (held in memory), never copied from the store: another run sharing a sensor_id
    may replace the stored calibration between analysis and export. The canonical
    calibration stays in the store for reuse; the returned table's paths are file
    names relative to the output. Shared by the vision and taxel tasks.
    """
    written: list[pathlib.Path] = []
    rows = table.to_pylist()
    for row in rows:
        calibration = calibrations[row["sensor_id"]]
        prefix = f"{base_path.name}.{store.directory(row['sensor_id']).name}"
        arrays = {
            "reference_array_path": ("reference.npy", calibration.reference),
            "noise_sigma_path": ("noise_sigma.npy", calibration.noise_sigma),
        }
        for column, (suffix, array) in arrays.items():
            target = base_path.with_name(f"{prefix}.{suffix}")
            np.save(target, array)
            written.append(target)
            row[column] = target.name
        if row["reference_frame_path"]:  # vision only; the tactile extra has cv2
            import cv2

            target = base_path.with_name(f"{prefix}.reference.png")
            cv2.imwrite(str(target), np.clip(calibration.reference, 0, 255).astype(np.uint8))
            written.append(target)
            row["reference_frame_path"] = target.name
    return written, pa.Table.from_pylist(rows, schema=table.schema)
