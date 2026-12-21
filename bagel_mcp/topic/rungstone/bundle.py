"""A topic registry for Rungstone bundles."""

import pyarrow as pa

from bagel_mcp.di import module
from bagel_mcp.source.rungstone.bundle import RungstoneBundle
from bagel_mcp.topic import base

#: What each table is, in words an agent can act on.
TABLE_DOCS = {
    "tags": "One row per signal: every tag of the PLC project, the tag map and the historian, "
    "merged by name. meaning_basis says where the meaning came from (confirmed, comment, "
    "io_map, inferred, unknown); treat anything but confirmed as a reading, and units or "
    "data_type may be empty when unknown. safety=true marks safety-system signals, whose "
    "logic Rungstone does not trace.",
    "logic_citations": "One row per read or write of a tag in the PLC logic: program, routine, "
    "kind (rung, line or network) and number, role, instruction, operand and the rung text. "
    "role = 'unknown' means the instruction could do either; count it as a possible writer. "
    "Join to tags on tag = name. This is the project file as supplied, which may differ from "
    "what the controller was running.",
    "historian": "Historian samples inside the manifest's windows, one row per tag per "
    "timestamp, as recorded (no downsampling). value is numeric (booleans 0/1) and null for "
    "text values, which are in value_text. Missing samples were left out, and time between "
    "windows was not exported: a gap is missing data, not a flat signal.",
    "alarms": "Alarm and event log rows: ts, source tag or alarm, message, priority and state "
    "as written (e.g. ACT, ACK, RTN). window names the historian window the row falls in, or "
    "is null when the bundle has no windows.",
    "trips": "One row per trip found on the manifest's trip_search signal: when, the nearest "
    "and earliest changes before it (dt_s in seconds, negative = before), and the full "
    "simultaneous / before / after change lists as JSON. A change before a trip is evidence, "
    "not proof of cause; changes in 'simultaneous' cannot be ordered at the sample rate.",
}

#: Column-level context, attached as Arrow field metadata for schema readers.
COLUMN_DOCS = {
    "tags": {
        "name": "tag name as written in the PLC project, else the tag map, else the historian",
        "meaning_basis": "confirmed, comment, io_map, inferred or unknown",
        "units": "engineering units from the tag map; empty when unknown",
        "data_type": "PLC data type, e.g. BOOL, REAL, TIMER; empty when unknown",
        "safety": "belongs to safety logic, which Rungstone never traces",
        "in_historian": "the historian file has this tag",
    },
    "logic_citations": {
        "member": "member or bit, e.g. DN or 0, when the operand is Tag.DN",
        "kind": "rung, line or network",
        "number": "rung, line or network number as the source numbers it",
        "role": "read, write, or unknown when the instruction could do either",
        "logic": "the rung or line text",
    },
    "historian": {
        "window": "window id from the manifest's windows",
        "ts": "sample time, ISO 8601, in the zone the manifest's time_note describes",
        "value": "numeric value, booleans as 0 and 1; null when the value is text",
        "value_text": "text of a non-numeric value; empty for numeric samples",
    },
    "trips": {
        "nearest_precursor_dt_s": "seconds relative to the trip, negative = before",
        "earliest_change_dt_s": "seconds relative to the trip, negative = before",
        "earliest_analog_dt_s": "seconds relative to the trip, negative = before",
        "simultaneous": "JSON: changes within one sample of the trip, order unresolved",
    },
}


def _topic(bundle: RungstoneBundle, topic: str) -> pa.Table:
    if topic not in bundle.tables:
        raise base.TopicNotFoundError(topic)
    return bundle.tables[topic]


class TopicRegistry(base.TopicRegistry):
    """A topic registry for Rungstone bundles: each table of the bundle is one topic.

    Descriptions end with the bundle's own time_note and notes, so the caveats
    Rungstone attaches travel with every topic an agent reads.
    """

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
        text = TABLE_DOCS.get(topic, f"Table '{topic}' from a Rungstone bundle.")
        # Rungstone asks readers to show these beside any answer from the bundle.
        manifest = data_source.manifest
        if manifest.get("time_note"):
            text += f" Times: {manifest['time_note']}."
        notes = manifest.get("notes") or []
        if notes:
            text += " Bundle notes: " + " ".join(notes)
        return text


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = TopicRegistry
