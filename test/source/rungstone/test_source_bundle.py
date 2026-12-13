import json
import pathlib

import pyarrow as pa
import pytest

from bagel_mcp.di.types import data_source
from bagel_mcp.source import errors
from bagel_mcp.source.rungstone import bundle as source
from test._fixtures import rungstone_bundle


def _edit_table(directory: pathlib.Path, table: str, **changes: object) -> None:
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["tables"][table].update(changes)
    path.write_text(json.dumps(manifest))


def test_should_resolve_rungstone_bundle_directory(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")

    assert data_source.resolve(str(bundle)) == data_source.DataSource.RUNGSTONE_BUNDLE


def test_should_not_claim_unrelated_manifest_directories(tmp_path: pathlib.Path) -> None:
    directory = tmp_path / "other"
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps({"magic": "SOMETHING_ELSE"}))

    assert not data_source.is_rungstone_bundle_directory(directory)
    assert not data_source.is_rungstone_bundle_directory(tmp_path / "missing")


@pytest.mark.parametrize("magic", ["rungstone-bundle-v2", "RUNGSTONE_BUNDLE", "rungstone"])
def test_should_reject_unknown_magic_clearly(tmp_path: pathlib.Path, magic: str) -> None:
    # A Rungstone-looking manifest is routed here, then refused with the magic named,
    # rather than falling through to the generic CSV reader.
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    rungstone_bundle.edit_manifest(bundle, magic=magic)

    assert data_source.resolve(str(bundle)) == data_source.DataSource.RUNGSTONE_BUNDLE
    with pytest.raises(errors.InvalidPathError, match=f"unknown magic '{magic}'"):
        source.SourceFactory(path=str(bundle))


def test_should_reject_a_newer_format_version_clearly(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    rungstone_bundle.edit_manifest(bundle, format_version=2)

    with pytest.raises(errors.InvalidPathError, match="format_version 2.*reads up to 1.*Upgrade"):
        source.SourceFactory(path=str(bundle))


@pytest.mark.parametrize("version", [0, -1, "1", 1.0, True, None])
def test_should_reject_an_invalid_format_version(tmp_path: pathlib.Path, version: object) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    rungstone_bundle.edit_manifest(bundle, format_version=version)

    with pytest.raises(errors.InvalidPathError, match="format_version"):
        source.SourceFactory(path=str(bundle))


def test_should_build_every_declared_table(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")

    built = source.SourceFactory(path=str(bundle)).build()

    assert set(built.tables) == set(rungstone_bundle.MANIFEST["tables"])
    for name, spec in rungstone_bundle.MANIFEST["tables"].items():
        assert built.tables[name].num_rows == spec["rows"]


def test_should_type_columns_from_the_manifest(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")

    tables = source.SourceFactory(path=str(bundle)).build().tables

    assert tables["logic_citations"].schema.field("rung").type == pa.int64()
    assert tables["historian"].schema.field("value").type == pa.float64()
    assert tables["historian"].schema.field("ts").type == pa.string()


def test_should_read_empty_cells_as_nulls(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")

    tables = source.SourceFactory(path=str(bundle)).build().tables

    cleared = tables["alarms"].to_pylist()[1]
    assert cleared["priority"] is None
    assert cleared["message"] is None
    assert tables["tags"].to_pylist()[0]["units"] is None


def test_should_surface_the_header_in_metadata(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")

    metadata = source.SourceFactory(path=str(bundle)).metadata

    assert metadata["format_version"] == 1
    assert metadata["rungstone_version"] == "0.3.0"
    assert metadata["created_at"] == "2026-12-01T09:00:00Z"
    assert metadata["project"] == {"name": "Line 3 packer"}
    assert metadata["sources"] == rungstone_bundle.MANIFEST["sources"]
    assert metadata["tables"] == sorted(rungstone_bundle.MANIFEST["tables"])


def test_a_known_table_may_be_left_out(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    manifest = json.loads((bundle / "manifest.json").read_text())
    del manifest["tables"]["historian"]
    (bundle / "manifest.json").write_text(json.dumps(manifest))

    built = source.SourceFactory(path=str(bundle)).build()

    assert "historian" not in built.tables


def test_an_extra_table_is_read_with_its_declared_types(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    (bundle / "notes.csv").write_text("id,text\n001,first\n")
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["tables"]["notes"] = {"columns": {"id": "string", "text": "string"}}
    (bundle / "manifest.json").write_text(json.dumps(manifest))

    built = source.SourceFactory(path=str(bundle)).build()

    assert built.tables["notes"].to_pylist() == [{"id": "001", "text": "first"}]


@pytest.mark.parametrize(
    ("table", "columns"),
    [
        ("tags", {"name": "string", "meaning": "string", "units": "string", "type": "string"}),
        (
            "logic_citations",
            {
                "tag": "string",
                "program": "string",
                "routine": "string",
                "rung": "string",
                "role": "string",
            },
        ),
        ("historian", {"tag": "string", "ts": "string", "value": "float"}),
    ],
)
def test_a_known_table_must_declare_its_required_columns(
    tmp_path: pathlib.Path, table: str, columns: dict[str, str]
) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    _edit_table(bundle, table, columns=columns)

    with pytest.raises(errors.InvalidPathError, match=table):
        source.SourceFactory(path=str(bundle))


def test_logic_citation_roles_are_read_or_write(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    csv = bundle / "logic_citations.csv"
    csv.write_text(csv.read_text().replace(",write\n", ",modify\n", 1))

    with pytest.raises(errors.InvalidPathError, match="role"):
        source.SourceFactory(path=str(bundle)).build()


def test_should_refuse_a_missing_table_file(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    (bundle / "trips.csv").unlink()

    with pytest.raises(errors.InvalidPathError, match="trips"):
        source.SourceFactory(path=str(bundle)).build()


def test_should_refuse_a_wrong_row_count(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    _edit_table(bundle, "historian", rows=6)

    with pytest.raises(errors.InvalidPathError, match="declares 6"):
        source.SourceFactory(path=str(bundle)).build()


def test_csv_header_must_match_the_manifest(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    csv = bundle / "tags.csv"
    csv.write_text(csv.read_text().replace("source_file", "origin", 1))

    with pytest.raises(errors.InvalidPathError, match="columns"):
        source.SourceFactory(path=str(bundle)).build()


@pytest.mark.parametrize("escape", ["parent", "absolute", "symlink"])
def test_table_paths_cannot_escape_the_bundle(tmp_path: pathlib.Path, escape: str) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    outside = tmp_path / "outside.csv"
    outside.write_text((bundle / "trips.csv").read_text())
    filename = "../outside.csv" if escape == "parent" else str(outside)
    if escape == "symlink":
        (bundle / "link.csv").symlink_to(outside)
        filename = "link.csv"
    _edit_table(bundle, "trips", file=filename)

    with pytest.raises(errors.InvalidPathError, match="within the bundle"):
        source.SourceFactory(path=str(bundle)).build()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rungstone_version", None),
        ("rungstone_version", ""),
        ("created_at", "yesterday"),
        ("created_at", None),
        ("project", None),
        ("project", {"name": ""}),
        ("project", "Line 3 packer"),
        ("sources", None),
        ("sources", [{"file": "x.L5X"}]),
        ("sources", [{"file": "x.L5X", "sha256": "ABC"}]),
        ("sources", [{"file": "x.L5X", "sha256": "A" * 64}]),
        ("sources", [{"file": "", "sha256": "a" * 64}]),
        ("tables", None),
        ("tables", []),
        ("tables", {"tags": None}),
    ],
)
def test_invalid_manifest_fields_are_rejected(
    tmp_path: pathlib.Path, field: str, value: object
) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    rungstone_bundle.edit_manifest(bundle, **{field: value})

    with pytest.raises(errors.InvalidPathError, match=field):
        source.SourceFactory(path=str(bundle))


@pytest.mark.parametrize(
    ("field", "value"),
    [("file", None), ("columns", {}), ("columns", {"name": "blob"}), ("rows", -1), ("rows", True)],
)
def test_invalid_table_specs_are_rejected(
    tmp_path: pathlib.Path, field: str, value: object
) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    _edit_table(bundle, "tags", **{field: value})

    with pytest.raises(errors.InvalidPathError, match="tags"):
        source.SourceFactory(path=str(bundle))


def test_should_refuse_a_directory_without_manifest(tmp_path: pathlib.Path) -> None:
    directory = tmp_path / "empty"
    directory.mkdir()

    with pytest.raises(errors.InvalidPathError):
        source.SourceFactory(path=str(directory))


def test_bundle_can_be_described_and_queried_through_server(tmp_path: pathlib.Path) -> None:
    from bagel_mcp import server

    path = str(rungstone_bundle.write_bundle(tmp_path / "bundle"))
    description = server.describe_data_source(path)
    assert any("Line 3 packer" in part["content"] for part in description)
    assert server.describe_topic(path, "logic_citations")
    result = server.query_messages(
        path=path,
        topic="logic_citations",
        sql_statement=(
            'SELECT COUNT(*) AS n FROM "logic_citations" '
            "WHERE \"logic_citations\"['role'] = 'write'"
        ),
    )
    assert result == [{"n": 2}]
