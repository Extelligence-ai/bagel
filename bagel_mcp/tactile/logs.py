"""Tactile frames in and reduced logs out, through Bagel's existing readers and writers.

- MCAP (file or directory, ROS 1 or ROS 2 encoded): ``mcap`` reader plus
  ``bagel_mcp.message.mcap.decoder_for`` to decode; ``bagel_mcp.pipeline.mcap_raw`` to
  write the reduced MCAP by raw record copy.
- ROS 1 ``.bag`` and ROS 2 ``.db3`` bags: the ``bagel_mcp.bags`` reader the sources
  already open (rosbags or the native ROS stack); ``bagel_mcp.bags.open_writer`` writes
  the reduced bag in the input's format, copying serialized bytes as recorded.

Either way the output has the input's topics, message types and message bytes.
"""

from __future__ import annotations

import dataclasses
import pathlib
from collections.abc import Iterator
from typing import TYPE_CHECKING, Protocol

from mcap.reader import make_reader

from bagel_mcp import bags
from bagel_mcp.message.mcap import decoder_for
from bagel_mcp.pipeline import mcap_raw
from bagel_mcp.tactile.images import COMPRESSED_TYPES, IMAGE_TYPES, TactileImage, decode_frame

if TYPE_CHECKING:
    from bagel_mcp.tactile.analyze import TactileAnalysis

TACTILE_TYPES = IMAGE_TYPES | COMPRESSED_TYPES


class TactileLog(Protocol):
    """A recorded log the tactile analysis can read and reduce."""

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
        result: TactileAnalysis,
        drop_other_topics: bool,
    ) -> pathlib.Path:
        """Write the reduced log at ``output`` (suffix added per format); return its path."""


class _KeepFilter:
    """Decide per message: tactile frames by (topic, frame index), others by flag."""

    def __init__(self, sensors: dict, result: TactileAnalysis, drop_other_topics: bool) -> None:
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
        if self._result.log_times.get(key) != log_time_ns:
            raise RuntimeError(f"Tactile frame order changed between passes on {topic!r}")
        return key in self._result.kept_frames


class McapLog:
    """An MCAP file or directory."""

    def __init__(self, mcap_files: list[pathlib.Path]) -> None:
        """Read these files, in order."""
        self.mcap_files = list(mcap_files)

    def image_topics(self) -> dict[str, str]:
        """Return image topics mapped to their schema name."""
        topics: dict[str, str] = {}
        for mcap_file in self.mcap_files:
            with open(mcap_file, "rb") as stream:
                summary = make_reader(stream).get_summary()
            if summary is None:
                continue
            for channel in summary.channels.values():
                schema = summary.schemas.get(channel.schema_id)
                if schema is not None and schema.name in TACTILE_TYPES:
                    topics[channel.topic] = schema.name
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

    def iter_frames(self, topics: list[str]) -> Iterator[TactileImage]:
        """Yield frames per file in log-time order, files in order."""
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
                    yield decode_frame(
                        schema.name if schema else "",
                        decoders[channel.id](message.data),
                        channel.topic,
                        index,
                        message.log_time,
                    )

    def records(
        self, sensors: dict, result: TactileAnalysis, drop_other_topics: bool = False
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
        result: TactileAnalysis,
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

    def image_topics(self) -> dict[str, str]:
        """Return image topics mapped to their type name."""
        return {
            t.name: t.type_name for t in self.reader.info.topics if t.type_name in TACTILE_TYPES
        }

    def message_count(self, topic: str) -> int:
        """Return the number of messages on ``topic`` (from the bag's metadata)."""
        return self.reader.info.topic(topic).message_count

    def iter_frames(self, topics: list[str]) -> Iterator[TactileImage]:
        """Yield frames in recorded time order."""
        if not topics:
            return
        types = self.image_topics()
        counters: dict[str, int] = {}
        for topic, timestamp_ns, msg in self.reader.messages(topics, None, None):
            index = counters.get(topic, 0)
            counters[topic] = index + 1
            yield decode_frame(types[topic], msg, topic, index, timestamp_ns)

    def write_reduced(
        self,
        output: pathlib.Path,
        sensors: dict,
        result: TactileAnalysis,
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
