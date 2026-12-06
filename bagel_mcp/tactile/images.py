"""Decode tactile camera messages to grayscale frames, and build them (fixtures, converters).

``sensor_msgs/Image`` and ``sensor_msgs/CompressedImage``, as decoded by Bagel's
readers (see ``bagel_mcp.tactile.logs``). Width, height and encoding come from each
message.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from bagel_mcp.tactile.msgtypes import COMPRESSED_TYPES, IMAGE_TYPES

__all__ = ["COMPRESSED_TYPES", "IMAGE_TYPES"]  # re-exported; defined without OpenCV

# encoding -> (dtype, channels, cv2 conversion to gray or None)
_RAW: dict[str, tuple[str, int, int | None]] = {
    "mono8": ("u1", 1, None),
    "8uc1": ("u1", 1, None),
    "mono16": ("u2", 1, None),
    "16uc1": ("u2", 1, None),
    "rgb8": ("u1", 3, cv2.COLOR_RGB2GRAY),
    "bgr8": ("u1", 3, cv2.COLOR_BGR2GRAY),
    "8uc3": ("u1", 3, cv2.COLOR_BGR2GRAY),
    "rgba8": ("u1", 4, cv2.COLOR_RGBA2GRAY),
    "bgra8": ("u1", 4, cv2.COLOR_BGRA2GRAY),
    "8uc4": ("u1", 4, cv2.COLOR_BGRA2GRAY),
}


class UnsupportedTactileImageError(ValueError):
    """The message type or pixel encoding cannot be read as a tactile frame."""


@dataclass
class TactileImage:
    """One decoded tactile frame (grayscale, uint8) and where it came from."""

    topic: str
    frame_index: int  # 0-based position of the message on its topic
    timestamp_ns: int  # header stamp; the log time when the stamp is zero
    log_time_ns: int
    encoding: str
    width: int
    height: int
    gray: np.ndarray


def _stamp_ns(header: object) -> int:
    stamp = getattr(header, "stamp", None)
    if stamp is None:
        return 0
    if hasattr(stamp, "nanosec"):  # ROS 2
        return int(stamp.sec) * 1_000_000_000 + int(stamp.nanosec)
    return int(stamp.secs) * 1_000_000_000 + int(stamp.nsecs)  # ROS 1


def raw_to_gray(  # noqa: PLR0913 -- one argument per sensor_msgs/Image field
    encoding: str, height: int, width: int, step: int, data: bytes, bigendian: bool = False
) -> np.ndarray:
    """Decode a ``sensor_msgs/Image`` buffer to an 8-bit grayscale array."""
    key = encoding.lower()
    if key not in _RAW:
        raise UnsupportedTactileImageError(f"unsupported image encoding {encoding!r}")
    dtype, channels, conversion = _RAW[key]
    if dtype == "u2":
        dtype = ">u2" if bigendian else "<u2"
    itemsize = np.dtype(dtype).itemsize
    rows = np.frombuffer(bytes(data), dtype=dtype).reshape(height, step // itemsize)
    pixels = rows[:, : width * channels]
    if channels > 1:
        pixels = pixels.reshape(height, width, channels)
    if itemsize == 2:  # noqa: PLR2004 -- 16-bit
        return (pixels.astype(np.uint16) >> 8).astype(np.uint8)
    pixels = np.ascontiguousarray(pixels)
    return cv2.cvtColor(pixels, conversion) if conversion is not None else pixels


def compressed_to_gray(data: bytes) -> np.ndarray:
    """Decode a ``sensor_msgs/CompressedImage`` payload (JPEG/PNG) to 8-bit grayscale."""
    gray = cv2.imdecode(np.frombuffer(bytes(data), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise UnsupportedTactileImageError("compressed image payload could not be decoded")
    return gray


def decode_frame(
    type_name: str, msg: object, topic: str, frame_index: int, log_time_ns: int
) -> TactileImage:
    """Turn one decoded ``Image`` / ``CompressedImage`` message into a ``TactileImage``.

    ``msg`` is whatever Bagel's readers decode (MCAP dynamic messages, rosbags or
    native ROS messages); only the standard field names are used.
    """
    if type_name in IMAGE_TYPES:
        gray = raw_to_gray(
            msg.encoding, msg.height, msg.width, msg.step, bytes(msg.data), bool(msg.is_bigendian)
        )
        encoding = str(msg.encoding)
    elif type_name in COMPRESSED_TYPES:
        gray = compressed_to_gray(bytes(msg.data))
        encoding = str(msg.format)
    else:
        raise UnsupportedTactileImageError(
            f"topic {topic!r} is {type_name}, not sensor_msgs/Image or CompressedImage"
        )
    stamp = _stamp_ns(msg.header)
    return TactileImage(
        topic=topic,
        frame_index=frame_index,
        timestamp_ns=stamp or int(log_time_ns),
        log_time_ns=int(log_time_ns),
        encoding=encoding,
        width=int(gray.shape[1]),
        height=int(gray.shape[0]),
        gray=gray,
    )


# ---- writing (test fixtures and the example dataset converters) -------------------

_HEADER_DEPS = """================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
"""

ROS2_IMAGE_MSGDEF = (
    "std_msgs/Header header\nuint32 height\nuint32 width\nstring encoding\n"
    "uint8 is_bigendian\nuint32 step\nuint8[] data\n" + _HEADER_DEPS
)
ROS2_COMPRESSED_MSGDEF = "std_msgs/Header header\nstring format\nuint8[] data\n" + _HEADER_DEPS


def ros2_header(timestamp_ns: int, frame_id: str) -> dict:
    """Build a ``std_msgs/Header`` dict for ``mcap_ros2.writer.Writer.write_message``."""
    return {
        "stamp": {"sec": timestamp_ns // 1_000_000_000, "nanosec": timestamp_ns % 1_000_000_000},
        "frame_id": frame_id,
    }


def ros2_image(timestamp_ns: int, frame_id: str, rgb: np.ndarray) -> dict:
    """Build a ``sensor_msgs/msg/Image`` dict (``rgb8``, or ``mono8`` for 2-D input)."""
    pixels = np.ascontiguousarray(rgb, dtype=np.uint8)
    height, width = pixels.shape[:2]
    channels = 1 if pixels.ndim == 2 else pixels.shape[2]  # noqa: PLR2004 -- gray
    return {
        "header": ros2_header(timestamp_ns, frame_id),
        "height": height,
        "width": width,
        "encoding": "mono8" if channels == 1 else "rgb8",
        "is_bigendian": 0,
        "step": width * channels,
        "data": pixels.tobytes(),
    }


def ros2_compressed(timestamp_ns: int, frame_id: str, rgb: np.ndarray, fmt: str = "jpeg") -> dict:
    """Build a ``sensor_msgs/msg/CompressedImage`` dict, JPEG or PNG encoded with OpenCV."""
    bgr = cv2.cvtColor(np.ascontiguousarray(rgb, dtype=np.uint8), cv2.COLOR_RGB2BGR)
    ok, buffer = cv2.imencode(".jpg" if fmt == "jpeg" else ".png", bgr)
    if not ok:
        raise ValueError("image encoding failed")
    return {"header": ros2_header(timestamp_ns, frame_id), "format": fmt, "data": buffer.tobytes()}
