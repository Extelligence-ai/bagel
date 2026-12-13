# Rungstone bundles (format version 1)

Rungstone defines this format, in
[docs/bagel-bundle.md](https://github.com/arunvenkatadri/rungstone/blob/main/docs/bagel-bundle.md)
of its repository. That document is the contract. This page records how Bagel
reads it.

A Rungstone bundle is a folder holding `manifest.json` and five CSV tables:
`tags`, `logic_citations`, `historian`, `alarms` and `trips`. It carries what
Rungstone read from a PLC project's files, its tag map, and historian and alarm
exports. Bagel loads each table as one topic.

Bagel reads the folder and nothing else. It never connects to a controller,
an OPC server, a historian or any other device, and it writes nothing back.
The bundle reports what the files say. Loading it does not verify or
certify the PLC logic, the tag meanings or the recorded values. A change
before a trip is evidence, not proof of cause.

## What Bagel checks

Bagel refuses a bundle, naming the reason, when:

- `manifest.json` has a `magic` other than `rungstone-bundle`. Any folder whose
  manifest looks like it came from Rungstone is routed to this reader. That
  includes a magic starting with `rungstone` and a manifest with a
  `rungstone_version` key. The reader then refuses it instead of the folder
  being read as plain CSV files.
- `format_version` is not `1`. A newer version gets "upgrade Bagel".
- the header is malformed: `created_at` is not ISO 8601, `project.name` is
  missing, or a `sources` entry lacks `role`, `path` or a 64-hex `sha256`.
- any of the five tables is absent. Rungstone always writes all five, and an
  empty table is just its header row.
- a table's `columns` does not declare the columns of format 1 with their
  types. Extra columns and extra tables are read with their declared types.
- a table's CSV header differs from its `columns` in name or order, it has no
  `rows` count or a different number of rows, or its `file` leads outside the
  folder.
- a `timestamp` cell is not ISO 8601 or a `json` cell is not JSON (empty
  cells are allowed). Fractional seconds of any precision are accepted.
- `logic_citations.role` holds a value other than `read`, `write` or `unknown`.

Column types are `string`, `int`, `float`, `bool`, `timestamp` and `json`.
An empty cell is null in `int`, `float` and `bool` columns, and the empty
string in `string` columns. `timestamp` and `json` cells stay strings.

## Reading a bundle

Point Bagel at the folder. `describe_data_source` returns the manifest header:
project, Rungstone version, sources with their sha256s, `time_note`, `windows`,
`trip_search` and `notes`. Each topic's description ends with the bundle's
`time_note` and `notes`, so they travel with any answer.

Message timestamps: `historian`, `alarms` and `trips` rows use their own `ts`.
`tags` and `logic_citations` rows have no instant of their own, so each carries
the manifest's `created_at`. They are not a time series. Rungstone usually
writes `ts` as found in the source, with no zone (see `time_note`). Bagel
places such times on its timeline as UTC. That is a convention for ordering,
not a claim about the site's clock.

Tables are loaded into memory. The format is meant for windows around events,
not for a full historian archive.

## Tests

`uv run pytest test/source/rungstone test/topic/rungstone test/message/rungstone`.

They read a small generated bundle (`test/_fixtures/rungstone_bundle.py`). They
also read Rungstone's golden pump-station bundle, copied unchanged into
`test/_fixtures/rungstone_pump_station/` (MIT; its LICENSE sits beside it and in THIRD_PARTY_NOTICES.md). They do not run
Rungstone or touch any controller.
