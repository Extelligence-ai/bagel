"""MCAP schema ids are file-local: one process reading two files must not mix decoders."""

import pathlib

from mcap.reader import make_reader
from mcap_ros2.writer import Writer

from bagel_mcp.message.mcap import decoder_for


def _write(path: pathlib.Path, datatype: str, msgdef: str, message: dict) -> None:
    with open(path, "wb") as stream:
        writer = Writer(stream)
        schema = writer.register_msgdef(datatype, msgdef)  # schema id 1 in both files
        writer.write_message("/t", schema, message, log_time=1, publish_time=1)
        writer.finish()


def _decode_first(path: pathlib.Path) -> object:
    with open(path, "rb") as stream:
        schema, channel, message = next(make_reader(stream).iter_messages())
        return decoder_for(schema, channel)(message.data)


def test_same_schema_id_different_types_across_files(tmp_path: pathlib.Path) -> None:
    _write(tmp_path / "a.mcap", "std_msgs/msg/String", "string data\n", {"data": "hello"})
    _write(tmp_path / "b.mcap", "example/msg/Pair", "int32 a\nint32 b\n", {"a": 7, "b": -3})
    assert _decode_first(tmp_path / "a.mcap").data == "hello"
    pair = _decode_first(tmp_path / "b.mcap")
    assert (pair.a, pair.b) == (7, -3)
    assert _decode_first(tmp_path / "a.mcap").data == "hello"
