"""Provide a data source factory for Rungstone bundles.

A Rungstone bundle is an offline export about a PLC project: its tags, where
the ladder logic reads and writes them, and excerpts of their history (historian
windows, alarms, trips). It is a folder holding a ``manifest.json`` and one CSV
per table; doc/formats/rungstone_bundle.md is the format.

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

#: Columns each known table must declare, with their types. A known table may
#: be absent from a bundle; one that is present carries at least these.
REQUIRED_COLUMNS: dict[str, dict[str, str]] = {
    "tags": {
        "name": "string",
        "meaning": "string",
        "units": "string",
        "type": "string",
        "source_file": "string",
    },
    "logic_citations": {
        "tag": "string",
        "program": "string",
        "routine": "string",
        "rung": "int",
        "role": "string",
    },
    "historian": {"tag": "string", "ts": "timestamp", "value": "float"},
    "alarms": {
        "ts": "timestamp",
        "tag": "string",
        "alarm": "string",
        "state": "string",
        "message": "string",
    },
    "trips": {"ts": "timestamp", "tag": "string", "cause": "string", "message": "string"},
}

ROLES = ("read", "write")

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


def _is_iso8601(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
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
            manifest = json.loads(manifest_file.read_text())
        except (OSError, ValueError):
            return {}
        return manifest if isinstance(manifest, dict) else {}

    @property
    def metadata(self) -> dict[str, Any]:
        """Return the bundle header: what project, written by which Rungstone, from what."""
        return {
            **self._file_based_metadata,
            "format_version": self._manifest.get("format_version"),
            "rungstone_version": self._manifest.get("rungstone_version"),
            "created_at": self._manifest.get("created_at"),
            "project": self._manifest.get("project", {}),
            "sources": self._manifest.get("sources", []),
            "tables": sorted(self._manifest.get("tables", {})),
        }

    def build(self) -> RungstoneBundle:
        """Load every table the manifest declares and return the bundle.

        A declared table whose file is missing, whose header disagrees with
        the manifest, or whose row count differs from the declared one raises
        rather than loading partially.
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
                strings_can_be_null=True,
            )
            try:
                table = pacsv.read_csv(file, convert_options=convert)
            except (pa.ArrowException, OSError) as exc:
                raise errors.InvalidPathError(
                    f"{file} could not be parsed as CSV: {type(exc).__name__}: {exc}"
                ) from exc

            if len(set(table.column_names)) != table.num_columns or set(table.column_names) != set(
                columns
            ):
                raise errors.InvalidPathError(
                    f"{file.name} columns do not match the manifest or contain duplicates"
                )

            declared = spec.get("rows")
            if declared is not None and table.num_rows != declared:
                raise errors.InvalidPathError(
                    f"{file.name} holds {table.num_rows} rows but the manifest declares {declared}"
                )

            if name == "logic_citations":
                roles = pc.unique(table["role"]).to_pylist()
                bad = sorted(str(role) for role in roles if role not in ROLES)
                if bad:
                    raise errors.InvalidPathError(
                        f"{file.name} has role values {bad}; each role must be 'read' or 'write'"
                    )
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
        if version > FORMAT_VERSION:
            raise errors.InvalidPathError(
                f"{self.path} is a Rungstone bundle with format_version {version}, but this "
                f"Bagel reads up to {FORMAT_VERSION}. Upgrade Bagel to read it."
            )

        self._validate_header()
        self._validate_tables()

    def _validate_header(self) -> None:
        manifest = self._manifest
        rungstone_version = manifest.get("rungstone_version")
        if not isinstance(rungstone_version, str) or not rungstone_version:
            raise errors.InvalidPathError("Manifest rungstone_version must be a non-empty string")
        if not _is_iso8601(manifest.get("created_at")):
            raise errors.InvalidPathError("Manifest created_at must be an ISO 8601 timestamp")
        project = manifest.get("project")
        if (
            not isinstance(project, dict)
            or not isinstance(project.get("name"), str)
            or not project["name"]
        ):
            raise errors.InvalidPathError("Manifest project must be an object with a name")
        sources = manifest.get("sources")
        if not isinstance(sources, list) or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("file"), str)
            or not entry["file"]
            or not isinstance(entry.get("sha256"), str)
            or not _SHA256.fullmatch(entry["sha256"])
            for entry in sources
        ):
            raise errors.InvalidPathError(
                "Manifest sources must be a list of {file, sha256} objects, "
                "sha256 as 64 lowercase hex digits"
            )

    def _validate_tables(self) -> None:
        tables = self._manifest.get("tables")
        if not isinstance(tables, dict):
            raise errors.InvalidPathError("Manifest tables must be an object")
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
            if rows is not None and (type(rows) is not int or rows < 0):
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
