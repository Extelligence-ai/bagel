"""Convert Touch and Go (GelSight, human probing in the wild) trials to MCAP for Bagel.

Output encoding (fixed): one ``sensor_msgs/msg/Image``, ``rgb8``, ROS 2 CDR, per
GelSight frame, on ``/gelsight/image_raw``, in an *uncompressed* MCAP (no chunk
compression), so byte numbers measure raw image payloads. Frames are decoded from the
trial's ``gelsight.mp4`` (already lossy H.264 at the source: the dataset ships video,
not raw frames) and written as raw pixels; resolution is read from the video.

Timestamps: ``time2.npy`` (plain float64 Unix seconds per GelSight frame, loaded with
``allow_pickle=False``). As in the dataset's ``extract_frame.py``, a trial has
``min(frames in video.mp4, frames in gelsight.mp4)`` frames, which is the frame index
space ``label.txt`` uses (trials without ``video.mp4``: the GelSight frame count).

Touch and Go: https://touch-and-go.github.io (CC BY 4.0).
Usage:
    uv run python examples/tactile/convert_touch_and_go.py <trial_dir> <out.mcap>
"""

from __future__ import annotations

import argparse
import pathlib

import cv2
import numpy as np
from mcap.writer import CompressionType
from mcap_ros2.writer import Writer

from bagel_mcp.tactile import images

TOPIC = "/gelsight/image_raw"


def frame_count(trial: pathlib.Path) -> int:
    """Frames per trial as the dataset defines them (min of the two videos).

    A few trials ship without ``video.mp4``; their count is the GelSight video's.
    """
    counts = []
    for name in ("video.mp4", "gelsight.mp4"):
        if not (trial / name).exists():
            if name == "gelsight.mp4":
                raise FileNotFoundError(f"{trial / name} is missing (incomplete download?)")
            continue
        capture = cv2.VideoCapture(str(trial / name))
        counts.append(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)))
        capture.release()
    return min(counts)


def timestamps_ns(trial: pathlib.Path, n: int) -> list[int]:
    """Per-frame GelSight timestamps in nanoseconds."""
    seconds = np.load(trial / "time2.npy", allow_pickle=False).astype(np.float64)
    if len(seconds) < n:
        raise ValueError(f"{trial}: time2.npy has {len(seconds)} stamps for {n} frames")
    return [round(float(s) * 1e9) for s in seconds[:n]]


def convert(
    trial: pathlib.Path,
    output: pathlib.Path,
    max_frames: int | None = None,
    compression: CompressionType = CompressionType.NONE,
) -> int:
    """Write the MCAP; return the number of frames.

    ``max_frames`` keeps only the first frames of a long trial; ``compression`` only
    changes the MCAP chunk compression, the messages are identical.
    """
    n = frame_count(trial)
    if max_frames is not None:
        n = min(n, max_frames)
    stamps = timestamps_ns(trial, n)
    output.parent.mkdir(parents=True, exist_ok=True)
    capture = cv2.VideoCapture(str(trial / "gelsight.mp4"))
    written = 0
    with open(output, "wb") as stream:
        writer = Writer(stream, compression=compression)
        schema = writer.register_msgdef("sensor_msgs/msg/Image", images.ROS2_IMAGE_MSGDEF)
        for ts in stamps:
            ok, bgr = capture.read()
            if not ok:
                break
            msg = images.ros2_image(ts, "gelsight", cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
            writer.write_message(TOPIC, schema, msg, log_time=ts, publish_time=ts)
            written += 1
        writer.finish()
    capture.release()
    return written


def main() -> None:
    """CLI."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("trial_dir", type=pathlib.Path)
    parser.add_argument("output", type=pathlib.Path)
    args = parser.parse_args()
    n = convert(args.trial_dir, args.output)
    print(f"{n} frames -> {args.output} (sensor_msgs/Image rgb8, uncompressed MCAP)")  # noqa: T201


if __name__ == "__main__":
    main()
