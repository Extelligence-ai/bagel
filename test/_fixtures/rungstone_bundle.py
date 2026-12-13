"""Rungstone bundles for tests (format version 1).

``write_bundle`` writes a miniature bundle shaped like the one Rungstone's
exporter writes (docs/bagel-bundle.md in github.com/arunvenkatadri/rungstone).
The project, tags and values are made up.

``GOLDEN`` is Rungstone's own golden pump-station bundle, copied unchanged from
fixtures/ops/pump_station/bagel_bundle_golden at rungstone commit
104af5709d374598677162f38d02892c5decf0f6. It is MIT licensed: the
LICENSE beside it and THIRD_PARTY_NOTICES.md carry the notice.
"""

import json
import pathlib
import shutil

GOLDEN = pathlib.Path(__file__).parent / "rungstone_pump_station"

MANIFEST = {
    "magic": "rungstone-bundle",
    "format_version": 1,
    "rungstone_version": "0.1.10",
    "generator": "rungstone/bagel_bundle",
    "created_at": "2026-12-01T09:00:00+00:00",
    "project": {"name": "Line 3 packer", "target": None},
    "sources": [
        {"role": "plc", "path": "Line3_Packer.L5X", "sha256": "a" * 64},
        {
            "role": "historian",
            "path": "historian_2026-11-30.csv",
            "sha256": "0123456789abcdef" * 4,
            "recorded_sha256": "0123456789abcdef" * 4,
            "changed_since_recorded": False,
        },
    ],
    "time_note": "times are as written in the file (no time zone in the data; "
    "confirm site local time vs UTC)",
    "windows": [
        {
            "window": 1,
            "start": "2026-11-30T14:00:00",
            "end": "2026-11-30T14:00:30",
            "reasons": ["trip 1"],
        }
    ],
    "trip_search": {
        "signal": "Pump_Run",
        "direction": "falling",
        "level": None,
        "lookback_s": 120.0,
        "baseline_s": 300.0,
        "post_s": 30.0,
    },
    "notes": ["Written from files only; no controller, server or device was contacted."],
    "tables": {
        "tags": {
            "file": "tags.csv",
            "rows": 3,
            "columns": {
                "name": "string",
                "meaning": "string",
                "meaning_basis": "string",
                "units": "string",
                "data_type": "string",
                "scope": "string",
                "alias_for": "string",
                "source_file": "string",
                "safety": "bool",
                "in_historian": "bool",
            },
        },
        "logic_citations": {
            "file": "logic_citations.csv",
            "rows": 3,
            "columns": {
                "tag": "string",
                "member": "string",
                "program": "string",
                "routine": "string",
                "kind": "string",
                "number": "int",
                "role": "string",
                "instruction": "string",
                "operand": "string",
                "source_file": "string",
                "logic": "string",
            },
        },
        "historian": {
            "file": "historian.csv",
            "rows": 4,
            "columns": {
                "window": "int",
                "ts": "timestamp",
                "tag": "string",
                "value": "float",
                "value_text": "string",
                "quality": "string",
            },
        },
        "alarms": {
            "file": "alarms.csv",
            "rows": 2,
            "columns": {
                "window": "int",
                "ts": "timestamp",
                "source": "string",
                "message": "string",
                "priority": "string",
                "state": "string",
            },
        },
        "trips": {
            "file": "trips.csv",
            "rows": 1,
            "columns": {
                "trip": "int",
                "signal": "string",
                "direction": "string",
                "ts": "timestamp",
                "window": "int",
                "nearest_precursor_tag": "string",
                "nearest_precursor_dt_s": "float",
                "nearest_precursor_detail": "string",
                "earliest_change_tag": "string",
                "earliest_change_dt_s": "float",
                "earliest_analog_tag": "string",
                "earliest_analog_dt_s": "float",
                "simultaneous": "json",
                "before": "json",
                "after": "json",
                "alarms_in_window": "int",
            },
        },
    },
}

CSVS = {
    "tags.csv": (
        "name,meaning,meaning_basis,units,data_type,scope,alias_for,source_file,safety,"
        "in_historian\n"
        "Pump_Run,Pump run command,comment,,BOOL,controller,,Line3_Packer.L5X,false,true\n"
        "TankTemp,Product tank temperature,confirmed,degC,REAL,controller,,"
        "Line3_Packer.L5X,false,true\n"
        "HighTempTrip,Tank over-temperature trip,inferred,,BOOL,Safety,,"
        "Line3_Packer.L5X,true,false\n"
    ),
    "logic_citations.csv": (
        "tag,member,program,routine,kind,number,role,instruction,operand,source_file,logic\n"
        "Pump_Run,,Filler,MainRoutine,rung,3,write,OTE,Pump_Run,Line3_Packer.L5X,"
        "XIO(HighTempTrip)OTE(Pump_Run);\n"
        "HighTempTrip,,Filler,MainRoutine,rung,3,read,XIO,HighTempTrip,Line3_Packer.L5X,"
        "XIO(HighTempTrip)OTE(Pump_Run);\n"
        "TankTemp,,Filler,Scaling,rung,0,unknown,MOV,TankTemp,Line3_Packer.L5X,"
        '"MOV(Raw_TT,TankTemp);"\n'
    ),
    "historian.csv": (
        "window,ts,tag,value,value_text,quality\n"
        "1,2026-11-30T14:00:00,TankTemp,81.5,,\n"
        "1,2026-11-30T14:00:20,TankTemp,91.2,,Good\n"
        "1,2026-11-30T14:00:20,Pump_Run,0.0,,\n"
        "1,2026-11-30T14:00:20,Mode,,Auto,\n"
    ),
    "alarms.csv": (
        "window,ts,source,message,priority,state\n"
        "1,2026-11-30T14:00:10,TankTemp,Tank temperature high,Medium,ACT\n"
        ",2026-11-30T15:00:00,TankTemp,Tank temperature high,Medium,RTN\n"
    ),
    "trips.csv": (
        "trip,signal,direction,ts,window,nearest_precursor_tag,nearest_precursor_dt_s,"
        "nearest_precursor_detail,earliest_change_tag,earliest_change_dt_s,"
        "earliest_analog_tag,earliest_analog_dt_s,simultaneous,before,after,alarms_in_window\n"
        "1,Pump_Run,falling,2026-11-30T14:00:20,1,HighTempTrip,-2.0,0 -> 1,HighTempTrip,-2.0,"
        'TankTemp,-10.0,[],"[{""tag"":""HighTempTrip"",""dt_s"":-2.0}]",[],1\n'
    ),
}


def write_bundle(directory: pathlib.Path) -> pathlib.Path:
    """Write the miniature bundle into ``directory`` and return it."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps(MANIFEST, indent=1))
    for name, content in CSVS.items():
        (directory / name).write_text(content)
    return directory


def copy_golden(directory: pathlib.Path) -> pathlib.Path:
    """Copy Rungstone's golden pump-station bundle into ``directory`` and return it."""
    shutil.copytree(GOLDEN, directory)
    return directory


def edit_manifest(directory: pathlib.Path, **changes: object) -> None:
    """Rewrite top-level manifest fields of a written bundle."""
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest.update(changes)
    path.write_text(json.dumps(manifest))
