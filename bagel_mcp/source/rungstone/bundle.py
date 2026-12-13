"""Provide a data source factory for Rungstone bundles.

A Rungstone bundle is an offline export about a PLC project: its tags, where
the PLC logic reads and writes them, and windows of their history (historian
samples, alarms, trips). It is a folder holding a ``manifest.json`` and one CSV
per table. Rungstone's docs/bagel-bundle.md defines the format;
doc/formats/rungstone_bundle.md records how Bagel reads it.

Each table becomes one Bagel topic. The adapter reads files only: it never
connects to a controller, historian or any other device. The bundle records what
Rungstone extracted, and reading it verifies nothing about the plant.
"""

import json
import pathlib
import re
from datetime import datetime
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
from pydantic import BaseModel, ConfigDict

from bagel_mcp.di import module
from bagel_mcp.source import base, errors

MAGIC = "rungstone-bundle"

#: The newest format_version this reader understands.
FORMAT_VERSION = 1

#: Manifest column types -> Arrow types. Timestamps stay ISO 8601 strings; the
#: message dataset turns them into epoch seconds. ``json`` cells are strings
#: for DuckDB's JSON functions.
TYPE_MAP: dict[str, pa.DataType] = {
    "string": pa.string(),
    "int": pa.int64(),
    "float": pa.float64(),
    "bool": pa.bool_(),
    "timestamp": pa.string(),
    "json": pa.string(),
}

#: The tables of format 1, each with the columns it must declare and their
#: types. Every bundle carries all five; a later Rungstone may append columns
#: or add tables without a version change, and those are read as declared.
REQUIRED_COLUMNS: dict[str, dict[str, str]] = {
    "tags": {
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
    "logic_citations": {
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
    "historian": {
        "window": "int",
        "ts": "timestamp",
        "tag": "string",
        "value": "float",
        "value_text": "string",
        "quality": "string",
    },
    "alarms": {
        "window": "int",
        "ts": "timestamp",
        "source": "string",
        "message": "string",
        "priority": "string",
        "state": "string",
    },
    "trips": {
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
}

#: ``unknown``: the instruction could read or write; Rungstone's own trace treats it as a writer.
ROLES = ("read", "write", "unknown")

_SHA256 = re.compile(r"[0-9a-f]{64}")


class RungstoneBundle(BaseModel):
    """A loaded Rungstone bundle: the manifest, and one Arrow table per topic."""

    manifest: dict[str, Any]
    tables: dict[str, pa.Table]

    model_config = ConfigDict(arbitrary_types_allowed=True)


def looks_like_rungstone(manifest: object) -> bool:
    """Whether a parsed manifest.json claims to come from Rungstone.

    Broader than an exact magic match on purpose: a bundle from a newer or
    different Rungstone is routed to this reader and refused with a reason,
    instead of being read as a plain folder of CSV files.
    """
    if not isinstance(manifest, dict):
        return False
    magic = manifest.get("magic")
    return (isinstance(magic, str) and magic.lower().startswith("rungstone")) or (
        "rungstone_version" in manifest
    )


_FRACTION = re.compile(r"(\.\d+)(?=[+-]\d\d:?\d\d$|$)")


def parse_iso8601(value: object) -> datetime | None:
    """Parse an ISO 8601 timestamp, or return None.

    Python 3.10's ``fromisoformat`` takes only 3 or 6 fractional digits and no
    ``Z``; Rungstone keeps whatever precision the source had, so the fraction
    is normalised to microseconds first.
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _FRACTION.sub(lambda m: (m.group(1) + "000000")[:7], text, count=1)
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _is_iso8601(value: object) -> bool:
    return parse_iso8601(value) is not None


def _check_cells(filename: str, table: pa.Table, columns: dict[str, str]) -> None:
    """Refuse timestamp cells that are not ISO 8601 and json cells that are not JSON.

    Both load as strings, so without this a garbage ``ts`` would load and the
    message timeline would quietly stamp its row with the bundle's created_at.
    Empty cells are allowed. Distinct values are checked once each.
    """
    for column, kind in columns.items():
        if kind == "timestamp":
            ok = _is_iso8601
        elif kind == "json":
            ok = _is_json
        else:
            continue
        for value in pc.unique(table[column]).to_pylist():
            if value and not ok(value):
                raise errors.InvalidPathError(
                    f"{filename} column '{column}' holds {value[:80]!r}, "
                    f"which is not a valid {kind}"
                )


def _is_json(value: str) -> bool:
    try:
        json.loads(value)
    except ValueError:
        return False
    return True


class SourceFactory(base.FileBasedSourceFactory):
    """A data source factory for reading a Rungstone bundle."""

    def __init__(self, path: str) -> None:
        """Initialize a Rungstone bundle data source factory.

        Args:
            path (str): Path to the bundle folder.

        """
        self._manifest = self._read_manifest(path)
        super().__init__(path=path)

    @staticmethod
    def _read_manifest(path: str) -> dict[str, Any]:
        manifest_file = pathlib.Path(path) / "manifest.json"
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return manifest if isinstance(manifest, dict) else {}

    @property
    def metadata(self) -> dict[str, Any]:
        """Return the bundle header: what project, written by which Rungstone, from what.

        ``time_note`` and ``notes`` are the caveats Rungstone asks a reader to
        show beside any answer drawn from the bundle.
        """
        manifest = self._manifest
        return {
            **self._file_based_metadata,
            "format_version": manifest.get("format_version"),
            "rungstone_version": manifest.get("rungstone_version"),
            "generator": manifest.get("generator"),
            "created_at": manifest.get("created_at"),
            "project": manifest.get("project", {}),
            "sources": manifest.get("sources", []),
            "time_note": manifest.get("time_note"),
            "windows": manifest.get("windows", []),
            "trip_search": manifest.get("trip_search"),
            "notes": manifest.get("notes", []),
            "tables": sorted(manifest.get("tables", {})),
        }

    def build(self) -> RungstoneBundle:
        """Load every table the manifest declares and return the bundle.

        A declared table whose file is missing, whose header disagrees with
        the manifest, whose row count differs from the declared one, or whose
        timestamp or json cells do not parse raises rather than loading partially.
        """
        tables: dict[str, pa.Table] = {}
        root = self.path.resolve()
        for name, spec in self._manifest["tables"].items():
            filename = pathlib.Path(spec.get("file", f"{name}.csv"))
            file = (root / filename).resolve()
            if filename.is_absolute() or not file.is_relative_to(root):
                raise errors.InvalidPathError(f"Table '{name}' must stay within the bundle")
            if not file.is_file():
                raise errors.InvalidPathError(
                    f"{self.path} declares table '{name}' in its manifest "
                    f"but {file.name} is missing"
                )
            columns = spec["columns"]
            convert = pacsv.ConvertOptions(
                column_types={col: TYPE_MAP[kind] for col, kind in columns.items()},
            )
            try:
                # RFC 4180 lets a quoted cell hold a newline; without this Arrow's
                # block chunker splits such a row once the file passes ~1 MB.
                table = pacsv.read_csv(
                    file,
                    parse_options=pacsv.ParseOptions(newlines_in_values=True),
                    convert_options=convert,
                )
            except (pa.ArrowException, OSError) as exc:
                raise errors.InvalidPathError(
                    f"{file} could not be parsed as CSV: {type(exc).__name__}: {exc}"
                ) from exc

            if table.column_names != list(columns):
                raise errors.InvalidPathError(
                    f"{file.name} columns do not match the manifest's columns in name and order"
                )

            declared = spec["rows"]
            if table.num_rows != declared:
                raise errors.InvalidPathError(
                    f"{file.name} holds {table.num_rows} rows but the manifest declares {declared}"
                )

            if name == "logic_citations":
                roles = pc.unique(table["role"]).to_pylist()
                bad = sorted(str(role) for role in roles if role not in ROLES)
                if bad:
                    raise errors.InvalidPathError(
                        f"{file.name} has role values {bad}; "
                        f"each role must be one of {', '.join(ROLES)}"
                    )
            _check_cells(file.name, table, columns)
            tables[name] = table

        return RungstoneBundle(manifest=self._manifest, tables=tables)

    def validate_path(self) -> tuple[bool, Exception | None]:
        """Validate that the given path is a Rungstone bundle this reader understands."""
        if not self.path.exists():
            return False, FileNotFoundError(self.path)

        if not self.path.is_dir():
            return False, errors.PathNotDirectoryError(self.path)

        try:
            self._validate_manifest()
        except errors.InvalidPathError as exc:
            return False, exc

        return True, None

    def _validate_manifest(self) -> None:
        """Check the header, the version and the table index before reading any CSV."""
        manifest = self._manifest
        if not manifest:
            raise errors.InvalidPathError(
                f"{self.path} is not a Rungstone bundle (no readable manifest.json)."
            )
        magic = manifest.get("magic")
        if magic != MAGIC:
            raise errors.InvalidPathError(
                f"{self.path} has unknown magic '{magic}' in manifest.json; "
                f"a Rungstone bundle declares '{MAGIC}'."
            )

        version = manifest.get("format_version")
        if type(version) is not int or version < 1:
            raise errors.InvalidPathError(
                f"{self.path}: format_version must be a positive integer, got {version!r}."
            )
        if version != FORMAT_VERSION:
            raise errors.InvalidPathError(
                f"{self.path} is a Rungstone bundle with format_version {version}, but this "
                f"Bagel reads up to {FORMAT_VERSION}. Upgrade Bagel to read it."
            )

        self._validate_header()
        self._validate_tables()

    def _validate_header(self) -> None:
        manifest = self._manifest
        rungstone_version = manifest.get("rungstone_version")
        if rungstone_version is not None and not isinstance(rungstone_version, str):
            raise errors.InvalidPathError("Manifest rungstone_version must be a string or null")
        if not _is_iso8601(manifest.get("created_at")):
            raise errors.InvalidPathError("Manifest created_at must be an ISO 8601 timestamp")
        project = manifest.get("project")
        if (
            not isinstance(project, dict)
            or not isinstance(project.get("name"), str)
            or not project["name"]
        ):
            raise errors.InvalidPathError("Manifest project must be an object with a name")
        time_note = manifest.get("time_note")
        if time_note is not None and not isinstance(time_note, str):
            raise errors.InvalidPathError("Manifest time_note must be a string")
        notes = manifest.get("notes", [])
        if not isinstance(notes, list) or any(not isinstance(note, str) for note in notes):
            raise errors.InvalidPathError("Manifest notes must be a list of strings")
        sources = manifest.get("sources")
        if not isinstance(sources, list) or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("role"), str)
            or not entry["role"]
            or not isinstance(entry.get("path"), str)
            or not entry["path"]
            or not isinstance(entry.get("sha256"), str)
            or not _SHA256.fullmatch(entry["sha256"])
            for entry in sources
        ):
            raise errors.InvalidPathError(
                "Manifest sources must be a list of {role, path, sha256} objects, "
                "sha256 as 64 lowercase hex digits"
            )

    def _validate_tables(self) -> None:
        tables = self._manifest.get("tables")
        if not isinstance(tables, dict):
            raise errors.InvalidPathError("Manifest tables must be an object")
        missing = sorted(set(REQUIRED_COLUMNS) - set(tables))
        if missing:
            raise errors.InvalidPathError(
                f"Manifest tables lacks {', '.join(missing)}; a format 1 bundle carries all of "
                f"{', '.join(REQUIRED_COLUMNS)}, an empty one as its header row alone"
            )
        for name, spec in tables.items():
            if not name or not isinstance(spec, dict):
                raise errors.InvalidPathError(f"Manifest tables: invalid spec for '{name}'")
            filename = spec.get("file", f"{name}.csv")
            if not isinstance(filename, str) or not filename or "\x00" in filename:
                raise errors.InvalidPathError(f"Invalid file for table '{name}'")
            # Without declared types Arrow would infer them, so a tag named "001"
            # would load as 1; every table must say what its columns are.
            columns = spec.get("columns")
            if (
                not isinstance(columns, dict)
                or not columns
                or any(
                    not col or not isinstance(kind, str) or kind not in TYPE_MAP
                    for col, kind in columns.items()
                )
            ):
                raise errors.InvalidPathError(f"Invalid columns for table '{name}'")
            rows = spec.get("rows")
            if type(rows) is not int or rows < 0:
                raise errors.InvalidPathError(f"Invalid row count for table '{name}'")
            for col, kind in REQUIRED_COLUMNS.get(name, {}).items():
                if columns.get(col) != kind:
                    raise errors.InvalidPathError(
                        f"Table '{name}' must declare column '{col}' as {kind} "
                        f"(found {columns.get(col)!r})"
                    )


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = SourceFactory
