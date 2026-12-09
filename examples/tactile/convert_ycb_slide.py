"""Convert YCB-Slide (DIGIT sliding on YCB objects) logs to MCAP for Bagel.

Output encoding (fixed): one ``sensor_msgs/msg/Image``, ``rgb8``, ROS 2 CDR, per DIGIT
frame, on ``/digit/image_raw``, in an *uncompressed* MCAP (no chunk compression), so
byte numbers measure raw image payloads. The JPEG frames of the dataset are decoded
to raw pixels; nothing else is changed (resolution is read from the files).

Timestamps: the dataset's own timestamps live in pickled ``.npy`` objects
(``digit_data.npy``), which this converter does not unpickle (loading a pickle runs
code). Frames are stamped at the documented 30 Hz capture rate instead, starting at
``--start-ns``: frame i -> start + round(i * 1e9 / 30).

Real logs: ``<object>/dataset_N/frames/frame_XXXXXXX.jpg``. Sim logs (TACTO):
``<object>/NN/tactile_images/<i>.jpg`` (+ ``gt_contactmasks/<i>.jpg``, read by the
benchmark for labels, not written to the MCAP).

YCB-Slide: https://github.com/rpl-cmu/YCB-Slide (MIT License per its README).
Usage:
    uv run python examples/tactile/convert_ycb_slide.py <dataset_dir> <out.mcap> [--sim]
"""

from __future__ import annotations

import argparse
import pathlib
import re

import cv2
from mcap.writer import CompressionType
from mcap_ros2.writer import Writer

from bagel_mcp.tactile import images

TOPIC = "/digit/image_raw"
FPS = 30.0
_NUMBER = re.compile(r"(\d+)")


def frame_files(log_dir: pathlib.Path, sim: bool) -> list[pathlib.Path]:
    """Return the log's DIGIT frames in capture order."""
    folder = log_dir / ("tactile_images" if sim else "frames")
    files = [p for p in folder.iterdir() if p.suffix == ".jpg"]
    return sorted(files, key=lambda p: int(_NUMBER.findall(p.stem)[-1]))


def convert(
    log_dir: pathlib.Path,
    output: pathlib.Path,
    sim: bool,
    start_ns: int,
    compression: CompressionType = CompressionType.NONE,
) -> int:
    """Write the MCAP; return the number of frames.

    ``compression`` only changes the MCAP chunk compression (the benchmark keeps its
    scratch copies zstd-compressed to save disk); messages are identical.
    """
    files = frame_files(log_dir, sim)
    output.parent.mkdir(parents=True, exist_ok=True)
    with open(output, "wb") as stream:
        writer = Writer(stream, compression=compression)
        schema = writer.register_msgdef("sensor_msgs/msg/Image", images.ROS2_IMAGE_MSGDEF)
        for i, path in enumerate(files):
            bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
            if bgr is None:
                raise ValueError(f"unreadable frame {path}")
            ts = start_ns + round(i * 1e9 / FPS)
            msg = images.ros2_image(ts, "digit", cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
            writer.write_message(TOPIC, schema, msg, log_time=ts, publish_time=ts)
        writer.finish()
    return len(files)


def main() -> None:
    """CLI."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("log_dir", type=pathlib.Path)
    parser.add_argument("output", type=pathlib.Path)
    parser.add_argument("--sim", action="store_true", help="TACTO sim log layout")
    parser.add_argument("--start-ns", type=int, default=1_600_000_000_000_000_000)
    args = parser.parse_args()
    n = convert(args.log_dir, args.output, args.sim, args.start_ns)
    print(f"{n} frames -> {args.output} (sensor_msgs/Image rgb8, uncompressed MCAP)")  # noqa: T201


if __name__ == "__main__":
    main()
