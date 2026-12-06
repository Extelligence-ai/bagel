"""Read tactile camera frames out of MCAP, and write them (fixtures, dataset converters).

Reads ``sensor_msgs/Image`` and ``sensor_msgs/CompressedImage`` in either ROS 1 or
ROS 2 encoding with the pure-Python MCAP decoders, so no ROS installation is needed.
Width, height and encoding come from each message. Decoder factories are created per
file: they cache decoders by schema id, and schema ids are only unique within a file.
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

import cv2
import numpy as np
from mcap.reader import make_reader
from mcap.records import Channel, Schema
from mcap_ros1.decoder import DecoderFactory as Ros1DecoderFactory
from mcap_ros2.decoder import DecoderFactory as Ros2DecoderFactory

IMAGE_TYPES = {"sensor_msgs/msg/Image", "sensor_msgs/Image"}
COMPRESSED_TYPES = {"sensor_msgs/msg/CompressedImage", "sensor_msgs/CompressedImage"}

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


def image_topics(mcap_files: Iterable[pathlib.Path]) -> dict[str, str]:
    """Map every Image/CompressedImage topic in the files to its schema name."""
    topics: dict[str, str] = {}
    for mcap_file in mcap_files:
        with open(mcap_file, "rb") as stream:
            summary = make_reader(stream).get_summary()
        if summary is None:
            continue
        for channel in summary.channels.values():
            schema = summary.schemas.get(channel.schema_id)
            if schema is not None and schema.name in IMAGE_TYPES | COMPRESSED_TYPES:
                topics[channel.topic] = schema.name
    return topics


class _FileDecoders:
    """Decoders for one MCAP file (schema ids are file-local)."""

    def __init__(self) -> None:
        self._factories = (Ros1DecoderFactory(), Ros2DecoderFactory())
        self._decoders: dict[int, object] = {}

    def decode(self, schema: Schema, channel: Channel, data: bytes) -> object:
        decoder = self._decoders.get(channel.id)
        if decoder is None:
            for factory in self._factories:
                decoder = factory.decoder_for(channel.message_encoding, schema)
                if decoder is not None:
                    break
            if decoder is None:
                raise UnsupportedTactileImageError(
                    f"no decoder for encoding {channel.message_encoding!r} on {channel.topic!r}"
                )
            self._decoders[channel.id] = decoder
        return decoder(data)


def iter_frames(mcap_files: Iterable[pathlib.Path], topics: list[str]) -> Iterator[TactileImage]:
    """Yield decoded frames of ``topics`` in log-time order (per file, files in order)."""
    if not topics:
        return
    counters: dict[str, int] = {}
    for mcap_file in mcap_files:
        decoders = _FileDecoders()
        with open(mcap_file, "rb") as stream:
            reader = make_reader(stream)
            for schema, channel, message in reader.iter_messages(
                topics=topics, log_time_order=True
            ):
                if schema is None or schema.name not in IMAGE_TYPES | COMPRESSED_TYPES:
                    raise UnsupportedTactileImageError(
                        f"topic {channel.topic!r} is not sensor_msgs/Image or CompressedImage"
                    )
                msg = decoders.decode(schema, channel, message.data)
                if schema.name in IMAGE_TYPES:
                    gray = raw_to_gray(
                        msg.encoding,
                        msg.height,
                        msg.width,
                        msg.step,
                        msg.data,
                        bool(msg.is_bigendian),
                    )
                    encoding = str(msg.encoding)
                else:
                    gray = compressed_to_gray(msg.data)
                    encoding = str(msg.format)
                index = counters.get(channel.topic, 0)
                counters[channel.topic] = index + 1
                stamp = _stamp_ns(msg.header)
                yield TactileImage(
                    topic=channel.topic,
                    frame_index=index,
                    timestamp_ns=stamp or int(message.log_time),
                    log_time_ns=int(message.log_time),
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
