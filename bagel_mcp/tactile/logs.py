"""Tactile frames in and reduced logs out, through Bagel's existing readers and writers.

- MCAP (file or directory, ROS 1 or ROS 2 encoded): ``mcap`` reader plus
  ``bagel_mcp.message.mcap.decoder_for`` to decode; ``bagel_mcp.pipeline.mcap_raw`` to
  write the reduced MCAP by raw record copy.
- ROS 1 ``.bag`` and ROS 2 ``.db3`` bags: the ``bagel_mcp.bags`` reader the sources
  already open (rosbags or the native ROS stack); ``bagel_mcp.bags.open_writer`` writes
  the reduced bag in the input's format, copying serialized bytes as recorded.

Either way the output has the input's topics, message types and message bytes. The
camera path reads ``image_topics`` / ``iter_frames``; the taxel path reads any message
type through ``topic_types`` / ``iter_messages`` (custom vendor types decode from the
definitions the log stores).
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Protocol

from mcap.exceptions import McapError
from mcap.reader import make_reader

from bagel_mcp import bags
from bagel_mcp.message.mcap import decoder_for
from bagel_mcp.pipeline import mcap_raw
from bagel_mcp.tactile.msgtypes import COMPRESSED_TYPES, IMAGE_TYPES

if TYPE_CHECKING:  # images needs OpenCV; only the camera path imports it, lazily
    from bagel_mcp.tactile.images import TactileImage

TACTILE_TYPES = IMAGE_TYPES | COMPRESSED_TYPES


class KeptMessages(Protocol):
    """What a tactile analysis decided to keep (vision or taxel)."""

    kept_frames: set[tuple[str, int]]
    log_times: dict[tuple[str, int], int]


# (topic, 0-based message index on its topic, log time ns, decoded message)
LogMessage = tuple[str, int, int, object]


class TactileLog(Protocol):
    """A recorded log the tactile analysis can read and reduce."""

    def topic_types(self) -> dict[str, str]:
        """Return every topic mapped to its message type name."""

    def iter_messages(self, topics: list[str]) -> Iterator[LogMessage]:
        """Yield decoded messages of ``topics`` in recorded order."""

    def image_topics(self) -> dict[str, str]:
        """Return image topics (Image / CompressedImage) mapped to their type name."""

    def iter_frames(self, topics: list[str]) -> Iterator[TactileImage]:
        """Yield decoded frames of ``topics`` in recorded order."""

    def message_count(self, topic: str) -> int:
        """Return the number of messages on ``topic`` (from the log's index)."""

    def write_reduced(
        self,
        output: pathlib.Path,
        sensors: dict,
        result: KeptMessages,
        drop_other_topics: bool,
    ) -> pathlib.Path:
        """Write the reduced log at ``output`` (suffix added per format); return its path."""


class _KeepFilter:
    """Decide per message: tactile frames by (topic, frame index), others by flag."""

    def __init__(self, sensors: dict, result: KeptMessages, drop_other_topics: bool) -> None:
        self._sensors = sensors
        self._result = result
        self._drop_other_topics = drop_other_topics
        self._counters: dict[str, int] = {}

    def keep(self, topic: str, log_time_ns: int) -> bool:
        if topic not in self._sensors:
            return not self._drop_other_topics
        index = self._counters.get(topic, 0)
        self._counters[topic] = index + 1
        key = (topic, index)
        logged = self._result.log_times.get(key)
        # Only a taxel analysis may leave a message without a row (an XELA message that
        # lists no sensors); it is dropped with the idle frames. Every camera message
        # has a row, so on the camera path a missing one is the order error it was.
        rowless_ok = getattr(self._result, "drops_rowless_messages", False)
        if (logged is None and not rowless_ok) or (logged is not None and logged != log_time_ns):
            raise RuntimeError(f"Tactile frame order changed between passes on {topic!r}")
        return key in self._result.kept_frames


def _natural_key(path: pathlib.Path) -> list[int | str]:
    """Sort key that puts ``recording_2.mcap`` before ``recording_10.mcap``."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.name)]


def _first_log_time(mcap_file: pathlib.Path) -> int | None:
    """Log time of the file's first message: its statistics, else its first message."""
    with open(mcap_file, "rb") as stream:
        reader = make_reader(stream)
        try:
            summary = reader.get_summary()
        except McapError:  # unindexed or truncated: fall back to reading a message
            summary = None
        if summary is not None and summary.statistics is not None:
            if summary.statistics.message_count == 0:
                return None
            return int(summary.statistics.message_start_time)
        stream.seek(0)
        for _, _, message in make_reader(stream).iter_messages(log_time_order=True):
            return int(message.log_time)
    return None


def chronological(mcap_files: list[pathlib.Path]) -> list[pathlib.Path]:
    """Order split files by first message log time; natural name order breaks ties.

    A directory listing sorts names as strings (``_10`` before ``_2``), which would hand
    the detectors frames out of time order. Files without messages go last.
    """
    if len(mcap_files) <= 1:
        return list(mcap_files)
    starts = {f: _first_log_time(f) for f in mcap_files}
    return sorted(
        mcap_files,
        key=lambda f: (starts[f] is None, starts[f] or 0, _natural_key(f)),
    )


class McapLog:
    """An MCAP file or directory."""

    def __init__(self, mcap_files: list[pathlib.Path]) -> None:
        """Read these files in recorded order (see ``chronological``)."""
        self.mcap_files = chronological(list(mcap_files))

    def topic_types(self) -> dict[str, str]:
        """Return every topic mapped to its schema name ('' when schemaless)."""
        topics: dict[str, str] = {}
        for mcap_file in self.mcap_files:
            with open(mcap_file, "rb") as stream:
                summary = make_reader(stream).get_summary()
            if summary is None:
                continue
            for channel in summary.channels.values():
                schema = summary.schemas.get(channel.schema_id)
                topics[channel.topic] = schema.name if schema is not None else ""
        return topics

    def message_count(self, topic: str) -> int:
        """Return the number of messages on ``topic`` (from the files' statistics)."""
        total = 0
        for mcap_file in self.mcap_files:
            with open(mcap_file, "rb") as stream:
                summary = make_reader(stream).get_summary()
            if summary is None or summary.statistics is None:
                continue
            for channel_id, count in summary.statistics.channel_message_counts.items():
                if summary.channels[channel_id].topic == topic:
                    total += count
        return total

    def image_topics(self) -> dict[str, str]:
        """Return image topics mapped to their schema name."""
        return {t: name for t, name in self.topic_types().items() if name in TACTILE_TYPES}

    def iter_messages(self, topics: list[str]) -> Iterator[LogMessage]:
        """Yield decoded messages per file in log-time order, files in order."""
        if not topics:
            return
        counters: dict[str, int] = {}
        for mcap_file in self.mcap_files:
            decoders: dict[int, object] = {}  # channel ids are file-local
            with open(mcap_file, "rb") as stream:
                for schema, channel, message in make_reader(stream).iter_messages(
                    topics=topics, log_time_order=True
                ):
                    if channel.id not in decoders:
                        decoders[channel.id] = decoder_for(schema, channel)
                    index = counters.get(channel.topic, 0)
                    counters[channel.topic] = index + 1
                    yield (
                        channel.topic,
                        index,
                        int(message.log_time),
                        decoders[channel.id](message.data),
                    )

    def iter_frames(self, topics: list[str]) -> Iterator[TactileImage]:
        """Yield frames per file in log-time order, files in order."""
        from bagel_mcp.tactile.images import decode_frame

        types = self.image_topics()
        for topic, index, log_time_ns, msg in self.iter_messages(topics):
            yield decode_frame(types.get(topic, ""), msg, topic, index, log_time_ns)

    def records(
        self, sensors: dict, result: KeptMessages, drop_other_topics: bool = False
    ) -> Iterator[mcap_raw.RawRecord]:
        """Yield the reduced log's raw records, ids made unique across files.

        ``mcap_raw.write_raw_messages`` registers schemas and channels by id, which MCAP
        only makes unique within a file; without the remap a directory whose files reuse
        an id would be written under the wrong channel.
        """
        keep = _KeepFilter(sensors, result, drop_other_topics)
        schema_ids: dict[tuple[int, int], int] = {}
        channel_ids: dict[tuple[int, int], int] = {}
        for file_index, mcap_file in enumerate(self.mcap_files):
            for source_schema, source_channel, message in mcap_raw.iter_raw_messages([mcap_file]):
                if not keep.keep(source_channel.topic, message.log_time):
                    continue
                schema = None
                if source_schema is not None:
                    key = (file_index, source_schema.id)
                    schema_ids.setdefault(key, len(schema_ids) + 1)
                    schema = dataclasses.replace(source_schema, id=schema_ids[key])
                key = (file_index, source_channel.id)
                channel_ids.setdefault(key, len(channel_ids) + 1)
                channel = dataclasses.replace(
                    source_channel, id=channel_ids[key], schema_id=schema.id if schema else 0
                )
                yield schema, channel, message

    def write_reduced(
        self,
        output: pathlib.Path,
        sensors: dict,
        result: KeptMessages,
        drop_other_topics: bool,
    ) -> pathlib.Path:
        """Write ``<output>.mcap``."""
        path = output.with_name(output.name + ".mcap")
        mcap_raw.write_raw_messages(path, self.records(sensors, result, drop_other_topics))
        return path


class BagLog:
    """A ROS 1 ``.bag`` or ROS 2 bag opened by ``bagel_mcp.bags``."""

    def __init__(self, reader: bags.Reader) -> None:
        """Use an open bag reader (the source factory's)."""
        self.reader = reader
        self.ros_version = reader.info.ros_version

    def topic_types(self) -> dict[str, str]:
        """Return every topic mapped to its type name."""
        return {t.name: t.type_name for t in self.reader.info.topics}

    def image_topics(self) -> dict[str, str]:
        """Return image topics mapped to their type name."""
        return {t: name for t, name in self.topic_types().items() if name in TACTILE_TYPES}

    def message_count(self, topic: str) -> int:
        """Return the number of messages on ``topic`` (from the bag's metadata)."""
        return self.reader.info.topic(topic).message_count

    def iter_messages(self, topics: list[str]) -> Iterator[LogMessage]:
        """Yield decoded messages in recorded time order."""
        if not topics:
            return
        counters: dict[str, int] = {}
        for topic, timestamp_ns, msg in self.reader.messages(topics, None, None):
            index = counters.get(topic, 0)
            counters[topic] = index + 1
            yield topic, index, int(timestamp_ns), msg

    def iter_frames(self, topics: list[str]) -> Iterator[TactileImage]:
        """Yield frames in recorded time order."""
        from bagel_mcp.tactile.images import decode_frame

        types = self.image_topics()
        for topic, index, timestamp_ns, msg in self.iter_messages(topics):
            yield decode_frame(types[topic], msg, topic, index, timestamp_ns)

    def write_reduced(
        self,
        output: pathlib.Path,
        sensors: dict,
        result: KeptMessages,
        drop_other_topics: bool,
    ) -> pathlib.Path:
        """Write ``<output>.bag`` (ROS 1) or the ``<output>`` bag directory (ROS 2)."""
        info = self.reader.info
        topics = [t.name for t in info.topics if t.name in sensors or not drop_other_topics]
        if self.ros_version == 1:
            path, storage = output.with_name(output.name + ".bag"), "sqlite3"
        else:
            path = output
            storage = "mcap" if info.storage_identifier == "mcap" else "sqlite3"
        keep = _KeepFilter(sensors, result, drop_other_topics)
        with bags.open_writer(path, ros_version=self.ros_version, storage=storage) as writer:
            for topic in topics:
                writer.add_topic(
                    dataclasses.replace(info.topic(topic), definition=self.reader.definition(topic))
                )
            for topic, timestamp_ns, data in self.reader.raw_messages(topics, None, None):
                if keep.keep(topic, timestamp_ns):
                    writer.write(topic, timestamp_ns, data)
        return path


def open_log(data_source: object) -> TactileLog:
    """Wrap what a Bagel source factory built: an MCAP bag or a ROS bag reader."""
    mcap_files = getattr(data_source, "mcap_files", None)
    if mcap_files is not None:
        return McapLog(list(mcap_files))
    if hasattr(data_source, "raw_messages") and hasattr(data_source, "info"):
        return BagLog(data_source)
    raise ValueError(
        "The tactile reduce task reads MCAP files or directories, ROS 1 .bag files and "
        f"ROS 2 bags; got {type(data_source).__name__}"
    )
