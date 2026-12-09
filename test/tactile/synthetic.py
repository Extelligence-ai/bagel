"""SYNTHETIC tactile fixture: rendered gel images, not recorded sensor data.

Builds the committed integration fixture ``test/tactile/fixtures/synthetic_tactile.mcap``
(regenerate with ``uv run python -m test.tactile.synthetic``). Every frame is rendered
from a deterministic model so the fixture carries ground truth and no third-party
data (no dataset license applies). It is small on purpose and is not a stand-in for
real sensor statistics; real numbers come from the benchmark.

A rebuild reproduces the committed file only with the locked dependencies on the same
kind of CPU it was made on (arm64). Three things change the bytes:
- the CPU's SIMD path for float32 ``np.exp`` (the contact blob in ``render``): x86_64
  with AVX2 or AVX-512, which every CI runner has, rounds 1-2 ulp differently, and a
  pixel lands on the other side of a rounding step;
- the ``mcap`` and ``zstandard`` versions (writer and chunk compression);
- the OpenCV build (the GelSight topic is JPEG-encoded).
Tests that need a variant build their reference with the same builder in the same
run; they never compare a rebuild with the committed file.

Two sensors, each idle -> press -> hold -> slide (slip) -> release -> idle:
- ``/digit/image_raw``: DIGIT-like, ``sensor_msgs/msg/Image`` rgb8, 48x36 @ 30 fps.
- ``/gelsight/image/compressed``: GelSight-Mini-like, ``CompressedImage`` JPEG,
  64x48 @ 25 fps, offset in time so the two sensors' events differ.
- ``/robot/status``: ``std_msgs/msg/String`` at 10 Hz (a non-tactile topic).
"""

from __future__ import annotations

import pathlib
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from mcap_ros2.writer import Writer

from bagel_mcp.tactile import images

FIXTURE = pathlib.Path(__file__).with_name("fixtures") / "synthetic_tactile.mcap"
START_NS = 1_700_000_000_000_000_000
DURATION_S = 7.0


@dataclass(frozen=True)
class Phase:
    """Ground-truth timeline of one synthetic sensor, seconds from the start."""

    press: float
    hold: float  # contact reaches full depth
    slide: float  # starts sliding
    slide_end: float
    release: float  # starts lifting
    lifted: float  # contact gone


DIGIT_PHASE = Phase(press=1.5, hold=1.8, slide=2.6, slide_end=3.4, release=3.6, lifted=3.9)
GELSIGHT_PHASE = Phase(press=4.0, hold=4.3, slide=4.9, slide_end=5.7, release=5.9, lifted=6.2)


def _background(width: int, height: int) -> np.ndarray:
    """Smooth LED-lit gel: a colour gradient per channel."""
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    r = 120 + 50 * x / width
    g = 110 + 40 * y / height
    b = 140 - 30 * (x + y) / (width + height)
    return np.stack([r, g, b], axis=-1)


def _depth(t: float, phase: Phase) -> float:
    if t < phase.press or t >= phase.lifted:
        return 0.0
    if t < phase.hold:
        return (t - phase.press) / (phase.hold - phase.press)
    if t < phase.release:
        return 1.0
    return 1.0 - (t - phase.release) / (phase.lifted - phase.release)


def _center(t: float, phase: Phase, width: int, height: int) -> tuple[float, float]:
    x0, y = 0.2 * width, 0.5 * height
    travel = 0.65 * width
    if t < phase.slide:
        return x0, y
    if t < phase.slide_end:
        return x0 + travel * (t - phase.slide) / (phase.slide_end - phase.slide), y
    return x0 + travel, y


def render(t: float, phase: Phase, width: int, height: int, rng: np.random.Generator) -> np.ndarray:
    """One RGB frame: background + textured indentation + sensor noise."""
    frame = _background(width, height)
    depth = _depth(t, phase)
    if depth > 0:
        cx, cy = _center(t, phase, width, height)
        y, x = np.mgrid[0:height, 0:width].astype(np.float32)
        radius = 0.18 * width
        blob = np.exp(-((x - cx) ** 2 + (y - cy) ** 2) / (2 * radius**2))
        # Object texture moves with the contact, so sliding produces optical flow.
        texture = 0.5 + 0.5 * np.sin((x - cx) * 1.3) * np.sin((y - cy) * 1.1)
        frame = frame - (depth * blob * (35 + 25 * texture))[..., None]
    frame = frame + rng.normal(0.0, 1.5, frame.shape)
    return np.clip(np.rint(frame), 0, 255).astype(np.uint8)


def build(
    path: pathlib.Path = FIXTURE, digit_stamp: Callable[[int], int] | None = None
) -> pathlib.Path:
    """Write the fixture deterministically.

    ``digit_stamp`` maps the DIGIT's log time to its header stamp (a stalled driver
    clock); the default stamps it with the log time, like the other topics.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(20261206)
    messages: list[tuple[int, str, str, dict]] = []
    for i in range(int(DURATION_S * 30)):
        t = i / 30
        ts = START_NS + round(t * 1e9)
        rgb = render(t, DIGIT_PHASE, 48, 36, rng)
        stamp = digit_stamp(ts) if digit_stamp else ts
        messages.append((ts, "/digit/image_raw", "image", images.ros2_image(stamp, "digit", rgb)))
    for i in range(int(DURATION_S * 25)):
        t = i / 25 + 0.013
        ts = START_NS + round(t * 1e9)
        rgb = render(t, GELSIGHT_PHASE, 64, 48, rng)
        msg = images.ros2_compressed(ts, "gelsight", rgb, "jpeg")
        messages.append((ts, "/gelsight/image/compressed", "compressed", msg))
    for i in range(int(DURATION_S * 10)):
        ts = START_NS + round(i / 10 * 1e9) + 7_000_000
        messages.append((ts, "/robot/status", "string", {"data": f"tick {i}"}))
    messages.sort(key=lambda m: (m[0], m[1]))

    with open(path, "wb") as stream:
        writer = Writer(stream)
        schemas = {
            "image": writer.register_msgdef("sensor_msgs/msg/Image", images.ROS2_IMAGE_MSGDEF),
            "compressed": writer.register_msgdef(
                "sensor_msgs/msg/CompressedImage", images.ROS2_COMPRESSED_MSGDEF
            ),
            "string": writer.register_msgdef("std_msgs/msg/String", "string data\n"),
        }
        for ts, topic, kind, msg in messages:
            writer.write_message(topic, schemas[kind], msg, log_time=ts, publish_time=ts)
        writer.finish()
    return path


if __name__ == "__main__":
    import platform
    import sys

    if platform.machine().lower() in ("x86_64", "amd64"):
        note = "note: an x86_64 AVX2/AVX-512 rebuild may differ in bytes from the arm64 one"
        print(note, file=sys.stderr)  # noqa: T201
    print(build())  # noqa: T201 -- CLI output
