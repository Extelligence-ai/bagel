"""A miniature Rungstone bundle for tests.

Follows doc/formats/rungstone_bundle.md (format version 1): a manifest.json
with the magic, header and per-table column types, beside one CSV per table.
The project, tags and values are made up.
"""

import json
import pathlib

MANIFEST = {
    "magic": "rungstone-bundle",
    "format_version": 1,
    "rungstone_version": "0.3.0",
    "created_at": "2026-12-01T09:00:00Z",
    "project": {"name": "Line 3 packer"},
    "sources": [
        {"file": "Line3_Packer.L5X", "sha256": "a" * 64},
        {"file": "historian_2026-11-30.csv", "sha256": "0123456789abcdef" * 4},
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
                "source_file": "string",
            },
        },
        "logic_citations": {
            "file": "logic_citations.csv",
            "rows": 4,
            "columns": {
                "tag": "string",
                "program": "string",
                "routine": "string",
                "rung": "int",
                "role": "string",
            },
        },
        "historian": {
            "file": "historian.csv",
            "rows": 5,
            "columns": {"window": "string", "tag": "string", "ts": "timestamp", "value": "float"},
        },
        "alarms": {
            "file": "alarms.csv",
            "rows": 2,
            "columns": {
                "ts": "timestamp",
                "tag": "string",
                "alarm": "string",
                "state": "string",
                "priority": "int",
                "message": "string",
            },
        },
        "trips": {
            "file": "trips.csv",
            "rows": 1,
            "columns": {
                "ts": "timestamp",
                "tag": "string",
                "cause": "string",
                "message": "string",
                "window": "string",
            },
        },
    },
}

CSVS = {
    "tags.csv": (
        "name,meaning,units,type,source_file\n"
        "Program:Filler.FillValve,Fill valve open command,,BOOL,Line3_Packer.L5X\n"
        "Program:Filler.TankTemp,Product tank temperature,degC,REAL,Line3_Packer.L5X\n"
        "Program:Filler.TankLevel,Product tank level,%,REAL,Line3_Packer.L5X\n"
        "Program:Safety.HighTempTrip,Tank over-temperature trip,,BOOL,Line3_Packer.L5X\n"
    ),
    "logic_citations.csv": (
        "tag,program,routine,rung,role\n"
        "Program:Filler.FillValve,Filler,MainRoutine,3,write\n"
        "Program:Filler.TankTemp,Safety,Interlocks,0,read\n"
        "Program:Safety.HighTempTrip,Safety,Interlocks,0,write\n"
        "Program:Safety.HighTempTrip,Filler,MainRoutine,3,read\n"
    ),
    "historian.csv": (
        "window,tag,ts,value\n"
        "w1,Program:Filler.TankTemp,2026-11-30T14:00:00Z,81.5\n"
        "w1,Program:Filler.TankTemp,2026-11-30T14:00:10Z,86.0\n"
        "w1,Program:Filler.TankTemp,2026-11-30T14:00:20Z,91.2\n"
        "w1,Program:Safety.HighTempTrip,2026-11-30T14:00:00Z,0\n"
        "w1,Program:Safety.HighTempTrip,2026-11-30T14:00:20Z,1\n"
    ),
    "alarms.csv": (
        "ts,tag,alarm,state,priority,message\n"
        "2026-11-30T14:00:10Z,Program:Filler.TankTemp,TankTempHigh,active,2,Tank temperature high\n"
        "2026-11-30T14:05:00Z,Program:Filler.TankTemp,TankTempHigh,cleared,,\n"
    ),
    "trips.csv": (
        "ts,tag,cause,message,window\n"
        "2026-11-30T14:00:20Z,Program:Safety.HighTempTrip,Program:Filler.TankTemp,"
        "Over-temperature trip,w1\n"
    ),
}


def write_bundle(directory: pathlib.Path) -> pathlib.Path:
    """Write the miniature bundle into ``directory`` and return it."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps(MANIFEST, indent=1))
    for name, content in CSVS.items():
        (directory / name).write_text(content)
    return directory


def edit_manifest(directory: pathlib.Path, **changes: object) -> None:
    """Rewrite top-level manifest fields of a written bundle."""
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest.update(changes)
    path.write_text(json.dumps(manifest))
