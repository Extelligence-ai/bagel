"""A topic registry for Rungstone bundles."""

import pyarrow as pa

from bagel_mcp.di import module
from bagel_mcp.source.rungstone.bundle import RungstoneBundle
from bagel_mcp.topic import base

#: What each table is, in words an agent can act on.
TABLE_DOCS = {
    "tags": "One row per tag of the PLC project: its name, what it stands for, engineering "
    "units, controller data type, and which source file it came from. Meaning and units "
    "are as Rungstone extracted them from the project; check them against the plant before "
    "relying on them.",
    "logic_citations": "One row per place in the ladder logic that reads or writes a tag: "
    "program, routine, rung number and role. Join to tags on tag = name; filter role = "
    "'write' to find what drives a tag.",
    "historian": "Recorded tag values in long form, one row per sample: tag, ts, value. "
    "These are excerpts (windows around events of interest), not a continuous record, so "
    "a gap between windows is missing data, not a flat signal.",
    "alarms": "Alarm transitions: when, on which tag, which alarm, and the state it moved "
    "to (e.g. active, cleared, acknowledged), with the alarm text.",
    "trips": "Trips (automatic shutdowns or interlock actions): when, the tag that recorded "
    "the trip, the recorded cause, and any free text. A window column, if present, names "
    "the historian window recorded around the trip.",
}

#: Column-level context, attached as Arrow field metadata for schema readers.
COLUMN_DOCS = {
    "tags": {
        "name": "tag name as it appears in the project",
        "meaning": "what the tag stands for, from its description or Rungstone's reading",
        "units": "engineering units; null when unitless or unknown",
        "type": "controller data type, e.g. BOOL, DINT, REAL",
        "source_file": "the manifest source the tag came from",
    },
    "logic_citations": {
        "tag": "the tag's name",
        "rung": "rung number within the routine, 0 first",
        "role": "read if the rung reads the tag, write if it writes it",
    },
    "historian": {
        "ts": "when the value was recorded, ISO 8601",
        "value": "the recorded value; BOOL tags are 0 or 1",
        "window": "groups the rows of one excerpt",
    },
}


def _topic(bundle: RungstoneBundle, topic: str) -> pa.Table:
    if topic not in bundle.tables:
        raise base.TopicNotFoundError(topic)
    return bundle.tables[topic]


class TopicRegistry(base.TopicRegistry):
    """A topic registry for Rungstone bundles: each table of the bundle is one topic."""

    def available_topics(self, data_source: RungstoneBundle) -> list[str]:
        """Return a list of available topic names."""
        return sorted(data_source.tables)

    def native_type_name(self, topic: str, data_source: RungstoneBundle) -> str:
        """Return the native type name for the given topic."""
        _topic(data_source, topic)
        return f"rungstone.bundle/{topic}"

    def message_count(self, topic: str, data_source: RungstoneBundle) -> int:
        """Return the number of messages for the given topic."""
        return _topic(data_source, topic).num_rows

    def struct(self, topic: str, data_source: RungstoneBundle) -> pa.StructType:
        """Return the PyArrow StructType for the given topic, with column docs."""
        table = _topic(data_source, topic)
        docs = COLUMN_DOCS.get(topic, {})
        return pa.struct(
            [
                pa.field(
                    f.name,
                    f.type,
                    metadata={base.DESCRIPTION_KEY: docs[f.name]} if f.name in docs else None,
                )
                for f in table.schema
            ]
        )

    def describe(self, topic: str, data_source: RungstoneBundle) -> str:
        """Return a human-readable description of the given topic."""
        _topic(data_source, topic)
        return TABLE_DOCS.get(topic, f"Table '{topic}' from a Rungstone bundle.")


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = TopicRegistry
