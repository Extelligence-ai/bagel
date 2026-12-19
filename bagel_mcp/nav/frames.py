"""Planar (SE(2)) geometry for navigation scoring: poses, timed tracks, polylines."""

import bisect
import math
from collections.abc import Iterable, Sequence

import numpy as np

Pose = tuple[float, float, float]  # x, y, yaw
Point = tuple[float, float]
ORIGIN: Pose = (0.0, 0.0, 0.0)


def wrap_angle(angle: float) -> float:
    """Return ``angle`` within [-pi, pi)."""
    return (angle + math.pi) % (2 * math.pi) - math.pi


def yaw_of(x: float, y: float, z: float, w: float) -> float:
    """Return the yaw of a quaternion."""
    return math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))


def compose(parent: Pose, child: Pose) -> Pose:
    """Return ``child``, given in ``parent``'s frame, in the frame ``parent`` is given in."""
    cos, sin = math.cos(parent[2]), math.sin(parent[2])
    return (
        parent[0] + cos * child[0] - sin * child[1],
        parent[1] + sin * child[0] + cos * child[1],
        wrap_angle(parent[2] + child[2]),
    )


def inverse(pose: Pose) -> Pose:
    """Return the transform that undoes ``pose``."""
    cos, sin = math.cos(pose[2]), math.sin(pose[2])
    return (
        -cos * pose[0] - sin * pose[1],
        sin * pose[0] - cos * pose[1],
        wrap_angle(-pose[2]),
    )


def distance(a: Sequence[float], b: Sequence[float]) -> float:
    """Return the planar distance between two points or poses."""
    return math.hypot(a[0] - b[0], a[1] - b[1])


class Track:
    """Poses over time."""

    def __init__(self, samples: Iterable[tuple[float, Pose]]) -> None:
        """Sort ``(seconds, pose)`` samples by time."""
        ordered = sorted(samples, key=lambda sample: sample[0])
        self.times = [t for t, _ in ordered]
        self.poses = [pose for _, pose in ordered]

    def __len__(self) -> int:
        """Return the number of samples."""
        return len(self.times)

    def latest(self, t: float) -> Pose | None:
        """Return the newest pose at or before ``t`` (a step function, never interpolated)."""
        index = bisect.bisect_right(self.times, t)
        return self.poses[index - 1] if index else None

    def interpolate(self, t: float, hold: float = 0.5, gap: float = 1.0) -> Pose | None:
        """Return the pose at ``t``.

        Samples more than ``gap`` seconds apart are a dropout, not a path to fill in:
        like the two ends of the track, each side is only held for ``hold`` seconds.
        """
        if not self.times:
            return None
        index = bisect.bisect_right(self.times, t)
        if index == 0:
            return self.poses[0] if self.times[0] - t <= hold else None
        if index == len(self.times):
            return self.poses[-1] if t - self.times[-1] <= hold else None
        t0, t1 = self.times[index - 1], self.times[index]
        a, b = self.poses[index - 1], self.poses[index]
        if t1 - t0 > gap:
            return a if t - t0 <= hold else b if t1 - t <= hold else None
        share = (t - t0) / (t1 - t0)
        return (
            a[0] + share * (b[0] - a[0]),
            a[1] + share * (b[1] - a[1]),
            wrap_angle(a[2] + share * wrap_angle(b[2] - a[2])),
        )


def polyline(points: Sequence[Point]) -> np.ndarray:
    """Return points as the ``(n, 2)`` array :func:`polyline_distance` takes."""
    return np.asarray(points, dtype=float).reshape(-1, 2)


def polyline_distance(point: Sequence[float], line: np.ndarray) -> float:
    """Return the distance from ``point`` to the nearest point of the polyline."""
    target = np.asarray(point[:2], dtype=float)
    if len(line) == 1:
        return float(np.hypot(*(target - line[0])))
    starts, steps = line[:-1], np.diff(line, axis=0)
    lengths = np.einsum("ij,ij->i", steps, steps)
    share = np.einsum("ij,ij->i", target - starts, steps) / np.where(lengths > 0, lengths, 1.0)
    nearest = starts + np.clip(share, 0.0, 1.0)[:, None] * steps
    return float(np.sqrt(np.min(np.sum((nearest - target) ** 2, axis=1))))


def path_length(line: np.ndarray) -> float:
    """Return the length of a polyline."""
    return float(np.sum(np.hypot(*np.diff(line, axis=0).T))) if len(line) > 1 else 0.0
