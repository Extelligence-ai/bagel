# Rungstone bundle format (version 1)

This is the contract between Rungstone, which writes the bundle, and Bagel,
which reads it. A change to anything below that an older reader would get
wrong needs a new `format_version`.

A Rungstone bundle describes the tags of a PLC project, where the ladder logic
reads and writes them, and excerpts of their recorded history. It is an
offline export: a folder of files. Bagel reads the folder and nothing else. It
never connects to a controller, a historian or any other device, and it writes
nothing back.

The bundle records what Rungstone extracted from its sources. It is not a
statement that a program, a tag's meaning or a recorded value is correct, and
neither Rungstone nor Bagel verifies or certifies anything by reading it.

## Layout

```text
my_bundle/
  manifest.json
  tags.csv
  logic_citations.csv
  historian.csv
  alarms.csv
  trips.csv
```

`manifest.json` indexes the tables. Each table is one CSV file, UTF-8, with a
header row and comma separators (RFC 4180 quoting). Bagel exposes each table
as one topic, named after its key in `tables`.

## manifest.json

```json
{
  "magic": "rungstone-bundle",
  "format_version": 1,
  "rungstone_version": "0.3.0",
  "created_at": "2026-12-01T09:00:00Z",
  "project": {"name": "Line 3 packer"},
  "sources": [
    {"file": "Line3_Packer.L5X", "sha256": "<64 lowercase hex digits>"},
    {"file": "historian_2026-11-30.csv", "sha256": "<64 lowercase hex digits>"}
  ],
  "tables": {
    "tags": {
      "file": "tags.csv",
      "rows": 4,
      "columns": {
        "name": "string",
        "meaning": "string",
        "units": "string",
        "type": "string",
        "source_file": "string"
      }
    }
  }
}
```

| Field | Type | Required | Meaning |
|---|---|---|---|
| `magic` | string | yes | Exactly `rungstone-bundle`. Anything else is not this format. |
| `format_version` | integer | yes | The version of this document the bundle follows. Currently `1`. |
| `rungstone_version` | string | yes | The Rungstone release that wrote the bundle. Informational. |
| `created_at` | string | yes | When the bundle was written, ISO 8601. No offset means UTC. |
| `project` | object | yes | `name` (string, required): the PLC project the bundle describes. |
| `sources` | list | yes | The input files Rungstone read: `file` (string, a name, not a path to open) and `sha256` (64 lowercase hex digits of the file's bytes). The files themselves are not part of the bundle. |
| `tables` | object | yes | Table name to table spec, below. |

Each table spec:

| Field | Type | Required | Meaning |
|---|---|---|---|
| `file` | string | no | The CSV file, relative to the bundle folder. Defaults to `<table>.csv`. It must stay inside the folder. |
| `rows` | integer | no | Number of data rows. If given, a different count is an error. |
| `columns` | object | yes | Column name to column type, in any order. Must match the CSV header exactly, with no duplicates. |

Column types: `string`, `int`, `float`, `bool` (`true`/`false`), `timestamp`
(ISO 8601 string; no offset means UTC) and `json` (a JSON document in a string
cell). An empty cell is null, not zero or an empty string.

## Tables

A bundle carries the tables it has data for. A table listed below may be left
out (a project exported without historian data has no `historian` table), but
a table that is present must declare at least the columns listed for it, with
those types. Extra columns and extra tables are allowed and are read with their
declared types.

### tags

One row per tag.

| Column | Type | Meaning |
|---|---|---|
| `name` | string | Tag name as it appears in the project, e.g. `Program:Filler.FillValve`. |
| `meaning` | string | What the tag stands for, in words: from the tag description or Rungstone's reading of it. |
| `units` | string | Engineering units, e.g. `degC`, `bar`; empty when unitless or unknown. |
| `type` | string | The controller data type, e.g. `BOOL`, `DINT`, `REAL`. |
| `source_file` | string | Which entry of `sources` the tag came from (its `file`). |

### logic_citations

One row per place in the logic that reads or writes a tag.

| Column | Type | Meaning |
|---|---|---|
| `tag` | string | The tag's `name`. |
| `program` | string | Program name. |
| `routine` | string | Routine name within the program. |
| `rung` | int | Rung number within the routine, 0 first. |
| `role` | string | `read` or `write`. |

### historian

Excerpts of recorded tag values: windows around events of interest, not a
continuous record. Long format, one row per sample.

| Column | Type | Meaning |
|---|---|---|
| `tag` | string | The tag's `name`. |
| `ts` | timestamp | When the value was recorded. |
| `value` | float | The recorded value. `BOOL` tags are `0` or `1`. |

Optional: `window` (string), an id that groups the rows of one excerpt.

### alarms

One row per alarm transition.

| Column | Type | Meaning |
|---|---|---|
| `ts` | timestamp | When the transition happened. |
| `tag` | string | The tag the alarm is on. |
| `alarm` | string | Alarm name. |
| `state` | string | e.g. `active`, `cleared`, `acknowledged`. |
| `message` | string | The alarm text. |

Optional: `priority` (int).

### trips

One row per trip (an automatic shutdown or interlock action).

| Column | Type | Meaning |
|---|---|---|
| `ts` | timestamp | When the trip happened. |
| `tag` | string | The tag that recorded the trip (the trip or first-out bit). |
| `cause` | string | The recorded cause, e.g. the first-out tag; empty if unknown. |
| `message` | string | Free text from the source. |

Optional: `window` (string), the `historian` window recorded around the trip.

## Versioning

- Bagel rejects a manifest whose `magic` is not exactly `rungstone-bundle`,
  naming the magic it found.
- Bagel rejects a `format_version` newer than the newest it reads (now `1`),
  naming both, so the fix (upgrade Bagel) is clear. It does not try to read a
  newer bundle partially.
- Adding an optional column, an optional table or an optional manifest field
  does not change the version. Renaming, removing or retyping a required
  column, table or field does.

## Reading a bundle in Bagel

Point Bagel at the folder. `describe_data_source` returns the manifest header
(project, Rungstone version, sources and their sha256s) and the table list;
`describe_topic` explains a table before you query it.

Message timestamps: `historian`, `alarms` and `trips` rows use their own `ts`.
`tags` and `logic_citations` rows have no instant of their own, so each carries
the manifest's `created_at`; they are not a time series.

Tables are loaded into memory, so this is meant for exported excerpts, not for
a full historian archive.

Tests: `uv run pytest test/source/rungstone test/topic/rungstone
test/message/rungstone`. They use a small generated bundle
(`test/_fixtures/rungstone_bundle.py`); they do not exercise Rungstone itself or
any controller.
