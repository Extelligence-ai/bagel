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

    assert tables["logic_citations"].schema.field("number").type == pa.int64()
    assert tables["tags"].schema.field("safety").type == pa.bool_()
    assert tables["historian"].schema.field("value").type == pa.float64()
    assert tables["historian"].schema.field("ts").type == pa.string()


def test_empty_cells_are_null_numbers_and_empty_strings(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")

    tables = source.SourceFactory(path=str(bundle)).build().tables

    assert tables["alarms"].to_pylist()[1]["window"] is None
    text_sample = tables["historian"].to_pylist()[3]
    assert text_sample["value"] is None
    assert text_sample["value_text"] == "Auto"
    assert text_sample["quality"] == ""
    assert tables["tags"].to_pylist()[0]["units"] == ""
    assert tables["tags"].to_pylist()[2]["safety"] is True


def test_should_surface_the_header_in_metadata(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")

    metadata = source.SourceFactory(path=str(bundle)).metadata

    manifest = rungstone_bundle.MANIFEST
    assert metadata["format_version"] == 1
    assert metadata["rungstone_version"] == "0.1.10"
    assert metadata["created_at"] == manifest["created_at"]
    for key in ("project", "sources", "time_note", "windows", "trip_search", "notes"):
        assert metadata[key] == manifest[key], key
    assert metadata["tables"] == sorted(rungstone_bundle.MANIFEST["tables"])


def test_every_table_of_the_format_must_be_present(tmp_path: pathlib.Path) -> None:
    # Rungstone always writes all five; an empty one is its header row alone.
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    manifest = json.loads((bundle / "manifest.json").read_text())
    del manifest["tables"]["historian"]
    (bundle / "manifest.json").write_text(json.dumps(manifest))

    with pytest.raises(errors.InvalidPathError, match="historian"):
        source.SourceFactory(path=str(bundle))


def test_an_empty_table_is_its_header_alone(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    header = (bundle / "trips.csv").read_text().split("\n", 1)[0]
    (bundle / "trips.csv").write_text(header + "\n")
    _edit_table(bundle, "trips", rows=0)

    built = source.SourceFactory(path=str(bundle)).build()

    assert built.tables["trips"].num_rows == 0
    assert built.tables["trips"].schema.field("ts").type == pa.string()


def test_an_extra_table_is_read_with_its_declared_types(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    (bundle / "notes.csv").write_text("id,text\n001,first\n")
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["tables"]["notes"] = {"rows": 1, "columns": {"id": "string", "text": "string"}}
    (bundle / "manifest.json").write_text(json.dumps(manifest))

    built = source.SourceFactory(path=str(bundle)).build()

    assert built.tables["notes"].to_pylist() == [{"id": "001", "text": "first"}]


@pytest.mark.parametrize(
    ("table", "columns"),
    [
        ("tags", {"name": "string", "meaning": "string", "units": "string"}),
        ("logic_citations", {"tag": "string", "number": "string", "role": "string"}),
        ("historian", {"window": "int", "tag": "string", "ts": "string", "value": "float"}),
    ],
)
def test_a_known_table_must_declare_its_required_columns(
    tmp_path: pathlib.Path, table: str, columns: dict[str, str]
) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    _edit_table(bundle, table, columns=columns)

    with pytest.raises(errors.InvalidPathError, match=table):
        source.SourceFactory(path=str(bundle))


def test_logic_citation_roles_are_read_write_or_unknown(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    csv = bundle / "logic_citations.csv"
    csv.write_text(csv.read_text().replace(",write,OTE,", ",modify,OTE,", 1))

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
        ("rungstone_version", 5),
        ("created_at", "yesterday"),
        ("created_at", None),
        ("project", None),
        ("project", {"name": ""}),
        ("project", {"target": None}),
        ("project", "Line 3 packer"),
        ("sources", None),
        ("sources", [{"role": "plc", "path": "x.L5X"}]),
        ("sources", [{"role": "plc", "path": "x.L5X", "sha256": "ABC"}]),
        ("sources", [{"role": "plc", "path": "x.L5X", "sha256": "A" * 64}]),
        ("sources", [{"role": "plc", "path": "", "sha256": "a" * 64}]),
        ("sources", [{"path": "x.L5X", "sha256": "a" * 64}]),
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
            "WHERE \"logic_citations\"['role'] = 'read'"
        ),
    )
    assert result == [{"n": 1}]


def test_rungstone_version_may_be_null(tmp_path: pathlib.Path) -> None:
    # The writer leaves it null when it runs outside the Rungstone plugin.
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    rungstone_bundle.edit_manifest(bundle, rungstone_version=None)

    assert source.SourceFactory(path=str(bundle)).metadata["rungstone_version"] is None


def test_should_read_rungstones_golden_bundle(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.copy_golden(tmp_path / "pump_station")
    manifest = json.loads((bundle / "manifest.json").read_text())

    assert data_source.resolve(str(bundle)) == data_source.DataSource.RUNGSTONE_BUNDLE
    built = source.SourceFactory(path=str(bundle)).build()

    assert set(built.tables) == set(source.REQUIRED_COLUMNS)
    for name, spec in manifest["tables"].items():
        assert built.tables[name].num_rows == spec["rows"]
        assert built.tables[name].column_names == list(spec["columns"])


def test_golden_bundle_answers_a_trip_question_through_server(tmp_path: pathlib.Path) -> None:
    from bagel_mcp import server

    path = str(rungstone_bundle.copy_golden(tmp_path / "pump_station"))
    description = server.describe_data_source(path)
    assert any("Pump Station" in part["content"] for part in description)
    result = server.query_messages(
        path=path,
        topic="trips",
        sql_statement=(
            "SELECT \"trips\"['signal'] AS signal, "
            '"trips"[\'nearest_precursor_tag\'] AS precursor FROM "trips"'
        ),
    )
    assert result == [{"signal": "P101_Run", "precursor": "PSL_101"}]


def test_a_large_table_with_quoted_newlines_loads(tmp_path: pathlib.Path) -> None:
    # Arrow parses CSV in blocks of about 1 MB and, unless told otherwise, cannot
    # tell a quoted newline from a row end once a cell straddles a block.
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    header = "window,ts,source,message,priority,state\n"
    row = (
        '1,2026-11-30T14:00:10,TankTemp,"Tank temperature high\nCheck the cooling loop",High,ACT\n'
    )
    count = 40_000
    (bundle / "alarms.csv").write_text(header + row * count)
    assert (bundle / "alarms.csv").stat().st_size > 1_000_000
    _edit_table(bundle, "alarms", rows=count)

    alarms = source.SourceFactory(path=str(bundle)).build().tables["alarms"]

    assert alarms.num_rows == count
    assert alarms["message"][count - 1].as_py() == "Tank temperature high\nCheck the cooling loop"


def test_header_order_must_match_the_manifest(tmp_path: pathlib.Path) -> None:
    # The format declares columns in file order.
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    csv = bundle / "alarms.csv"
    lines = csv.read_text().splitlines()
    swapped = [",".join([*cells[1::-1], *cells[2:]]) for cells in (ln.split(",") for ln in lines)]
    csv.write_text("\n".join(swapped) + "\n")

    with pytest.raises(errors.InvalidPathError, match="order"):
        source.SourceFactory(path=str(bundle)).build()


def test_every_table_declares_its_row_count(tmp_path: pathlib.Path) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    manifest = json.loads((bundle / "manifest.json").read_text())
    del manifest["tables"]["trips"]["rows"]
    (bundle / "manifest.json").write_text(json.dumps(manifest))

    with pytest.raises(errors.InvalidPathError, match="row count for table 'trips'"):
        source.SourceFactory(path=str(bundle))


@pytest.mark.parametrize(
    ("table", "old", "new", "column"),
    [
        ("historian", "2026-11-30T14:00:20,TankTemp", "not a time,TankTemp", "ts"),
        ("trips", ',[],"[{', ',[oops,"[{', "simultaneous"),
    ],
)
def test_timestamp_and_json_cells_must_parse(
    tmp_path: pathlib.Path, table: str, old: str, new: str, column: str
) -> None:
    # A garbage ts would otherwise load and be stamped silently with created_at.
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    csv = bundle / f"{table}.csv"
    assert old in csv.read_text()
    csv.write_text(csv.read_text().replace(old, new, 1))

    with pytest.raises(errors.InvalidPathError, match=column):
        source.SourceFactory(path=str(bundle)).build()


def test_manifest_is_read_as_utf8_whatever_the_locale(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = rungstone_bundle.write_bundle(tmp_path / "bundle")
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["project"]["name"] = "Pumpstation Süd"
    (bundle / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
    real = pathlib.Path.read_text

    def ascii_default(
        self: pathlib.Path, encoding: str | None = None, errors: str | None = None
    ) -> str:
        return real(self, encoding=encoding or "ascii", errors=errors)

    monkeypatch.setattr(pathlib.Path, "read_text", ascii_default)

    assert data_source.resolve(str(bundle)) == data_source.DataSource.RUNGSTONE_BUNDLE
    metadata = source.SourceFactory(path=str(bundle)).metadata
    assert metadata["project"]["name"] == "Pumpstation Süd"
