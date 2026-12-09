"""Unit tests for the JSON-safe conversion applied to tool results.

query_messages hands pandas records to the MCP layer; DuckDB LIST/ARRAY columns
arrive as numpy arrays (or masked arrays when they hold NULLs) and BLOB columns as
bytearray, none of which pydantic can serialize. `jsonable` turns them into plain
Python values.
"""

import datetime
import json
import math

import duckdb
import numpy as np
import pandas as pd
import pytest

from bagel_mcp.jsonable import SUMMARY_HEAD_ELEMENTS, jsonable, jsonable_records
from bagel_mcp.settings import settings


def test_ndarray_becomes_list() -> None:
    out = jsonable(np.array([1.5, 2.5]))
    assert out == [1.5, 2.5]
    assert all(type(v) is float for v in out)


def test_numpy_scalars_become_python_scalars() -> None:
    assert type(jsonable(np.float32(1.5))) is float
    assert type(jsonable(np.int64(7))) is int
    assert type(jsonable(np.uint8(3))) is int
    assert jsonable(np.bool_(True)) is True
    assert type(jsonable(np.str_("x"))) is str


def test_non_finite_floats_stay_floats() -> None:
    """NaN/Inf inside arrays get the same treatment as a top-level float column."""
    out = jsonable(np.array([np.nan, np.inf, -np.inf]))
    assert math.isnan(out[0])
    assert out[1:] == [math.inf, -math.inf]
    assert math.isnan(jsonable(np.float64("nan")))


def test_nested_object_arrays_recurse() -> None:
    nested = np.array(
        [np.array([1, 2], dtype=np.int32), np.array([3, 4], dtype=np.int32)], dtype=object
    )
    assert jsonable(nested) == [[1, 2], [3, 4]]


def test_dicts_and_lists_recurse() -> None:
    value = {"a": [np.int64(1), {"b": np.array([2.0])}], "c": (np.float64(3.0),)}
    assert jsonable(value) == {"a": [1, {"b": [2.0]}], "c": [3.0]}


def test_masked_array_nulls_become_none() -> None:
    masked = np.ma.masked_array([0, 1], mask=[True, False], dtype=np.int32)
    assert jsonable(masked) == [None, 1]


def test_datetime_arrays_and_nat() -> None:
    out = jsonable(np.array(["2024-01-01T00:00:00.5"], dtype="datetime64[ns]"))
    assert out == [pd.Timestamp("2024-01-01T00:00:00.5")]
    assert isinstance(out[0], datetime.datetime)
    assert jsonable(np.array(["NaT"], dtype="datetime64[us]")) == [None]
    assert jsonable(pd.NaT) is None
    assert jsonable(np.datetime64("NaT", "us")) is None
    assert jsonable(pd.NA) is None


def test_long_array_is_summarized() -> None:
    cap = settings.QUERY_MAX_ARRAY_ELEMENTS
    out = jsonable(np.arange(cap + 1, dtype=np.float64))
    assert out["truncated"] is True
    assert out["length"] == cap + 1
    assert out["dtype"] == "float64"
    assert out["head"] == [float(i) for i in range(len(out["head"]))]
    assert len(out["head"]) < cap
    assert jsonable(np.arange(cap)) == list(range(cap))


def test_long_python_list_is_summarized() -> None:
    cap = settings.QUERY_MAX_ARRAY_ELEMENTS
    out = jsonable(list(range(cap + 1)))
    assert out["truncated"] is True
    assert out["length"] == cap + 1


def test_cap_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "QUERY_MAX_ARRAY_ELEMENTS", 4)
    assert jsonable(np.arange(4)) == [0, 1, 2, 3]
    assert jsonable(np.arange(5))["truncated"] is True


def test_large_uint8_array_is_summarized_as_binary() -> None:
    """An image's uint8[] data must not be dumped as a million integers."""
    pixels = np.zeros(640 * 480 * 3, dtype=np.uint8)
    out = jsonable(pixels)
    assert out == {
        "truncated": True,
        "length": pixels.size,
        "dtype": "uint8",
        "head": [0] * len(out["head"]),
    }
    assert len(json.dumps(out)) < 1024


def test_bytes_are_summarized() -> None:
    small = jsonable(bytearray(b"\xaa\xbb"))
    assert small == {"dtype": "bytes", "length": 2, "head_hex": "aabb", "truncated": False}
    big = jsonable(bytes(range(256)) * 100)
    assert big["length"] == 25_600
    assert big["truncated"] is True
    assert big["head_hex"].startswith("000102")
    assert jsonable(memoryview(b"\x01"))["head_hex"] == "01"


def test_plain_values_pass_through() -> None:
    stamp = pd.Timestamp("2024-01-01")
    for value in (None, 1, 1.5, "s", True, stamp):
        assert jsonable(value) is value


def test_records_from_duckdb_dump_as_json() -> None:
    df = duckdb.sql(
        "SELECT [1, 2]::UTINYINT[] AS a, ['1.0', 'nan']::DOUBLE[] AS b, [[1, 2], [3, 4]] AS c, "
        "[NULL, 1] AS d, ['x', 'y'] AS e, [1.0, 2.0]::DOUBLE[2] AS f, '\\xAA'::BLOB AS g, "
        "{'v': [1, 2]} AS h, 2::HUGEINT AS i"
    ).to_df()
    rows = jsonable_records(df.to_dict(orient="records"))
    json.dumps(rows)  # no numpy / bytes left
    row = rows[0]
    assert row["a"] == [1, 2]
    assert row["b"][0] == 1.0
    assert math.isnan(row["b"][1])
    assert row["c"] == [[1, 2], [3, 4]]
    assert row["d"] == [None, 1]
    assert row["e"] == ["x", "y"]
    assert row["f"] == [1.0, 2.0]
    assert row["g"]["head_hex"] == "aa"
    assert row["h"] == {"v": [1, 2]}


def test_nested_lists_share_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A LIST of LISTs is capped by its total, not per level (1000 x 1000 is one cell)."""
    monkeypatch.setattr(settings, "QUERY_MAX_ARRAY_ELEMENTS", 6)
    assert jsonable([[1, 2, 3], [4, 5, 6]]) == [[1, 2, 3], [4, 5, 6]]
    out = jsonable([[1, 2, 3], [4, 5, 6, 7]])
    assert out == {"truncated": True, "length": 7, "dtype": "object", "head": [1, 2, 3, 4, 5, 6, 7]}


def test_nested_object_ndarray_just_over_cap() -> None:
    cap = settings.QUERY_MAX_ARRAY_ELEMENTS
    rows = np.empty(2, dtype=object)
    rows[0] = np.arange(cap // 2, dtype=np.float64)
    rows[1] = np.arange(cap - cap // 2 + 1, dtype=np.float64)
    out = jsonable(rows)
    assert out["truncated"] is True
    assert out["length"] == cap + 1
    assert out["head"] == [float(i) for i in range(SUMMARY_HEAD_ELEMENTS)]
    rows[1] = rows[1][:-1]
    assert len(jsonable(rows)) == 2  # exactly at the cap: returned in full


def test_list_of_structs_counts_struct_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "QUERY_MAX_ARRAY_ELEMENTS", 4)
    assert jsonable([{"v": [1, 2]}, {"v": [3, 4]}]) == [{"v": [1, 2]}, {"v": [3, 4]}]
    assert jsonable([{"v": [1, 2]}, {"v": [3, 4, 5]}])["length"] == 5


def test_summarized_masked_array_head_maps_masked_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "QUERY_MAX_ARRAY_ELEMENTS", 2)
    masked = np.ma.masked_array([0, 1, 2], mask=[True, False, True], dtype=np.int32)
    assert jsonable(masked)["head"] == [None, 1, None]
