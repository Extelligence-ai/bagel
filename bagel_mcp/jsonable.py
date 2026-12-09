"""Convert query results into values the MCP layer can serialize.

`DuckDBPyRelation.to_df()` turns LIST/ARRAY columns (covariance matrices, taxel
grids, image `uint8[] data`) into numpy arrays, masked arrays when they hold NULLs,
and BLOB columns into `bytearray`. pydantic serializes none of those, so a tool that
returns pandas records fails with "Unable to serialize unknown type:
numpy.ndarray". `jsonable` rewrites such values into plain Python ones at the tool
boundary.

Arrays longer than `settings.QUERY_MAX_ARRAY_ELEMENTS`, and every binary blob, come
back as a summary (`length`, `dtype`, a short head, `truncated`) rather than being
dumped into the model's context. Non-finite floats stay floats, so NaN/Inf inside an
array serialize exactly like a NaN/Inf scalar column.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable
from typing import Any

import numpy as np
import pandas as pd

from bagel_mcp.settings import settings

# Elements of an over-long array (or bytes of a blob) kept in its summary.
SUMMARY_HEAD_ELEMENTS = 8
SUMMARY_HEAD_BYTES = 32


def jsonable_records(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply `jsonable` to every value of every record."""
    return [{key: jsonable(value) for key, value in record.items()} for record in records]


def jsonable(value: object) -> object:  # noqa: PLR0911 -- one return per value kind
    """Return `value` with numpy, pandas-null and binary values made JSON-safe."""
    if isinstance(value, np.ndarray):
        return _array(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return _blob(bytes(value))
    if isinstance(value, dict):
        return {key: jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        if len(value) > settings.QUERY_MAX_ARRAY_ELEMENTS:
            return _summary(len(value), "object", value[:SUMMARY_HEAD_ELEMENTS])
        return [jsonable(item) for item in value]
    if value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, np.datetime64 | np.timedelta64):
        return None if np.isnat(value) else _temporal(value)
    if isinstance(value, np.generic):
        return value.item()
    return value


def _array(array: np.ndarray) -> object:
    if array.size > settings.QUERY_MAX_ARRAY_ELEMENTS:
        head = array.ravel()[:SUMMARY_HEAD_ELEMENTS]
        return _summary(int(array.size), str(array.dtype), head)
    if isinstance(array, np.ma.MaskedArray):
        # tolist() maps masked (NULL) elements to None.
        return jsonable(array.tolist())
    if array.dtype.kind in "MmO":
        # datetime64/timedelta64 elements need pandas; object elements may nest.
        return [jsonable(item) for item in array]
    return array.tolist()


def _temporal(value: np.datetime64 | np.timedelta64) -> datetime.datetime | datetime.timedelta:
    # np.datetime64[ns].item() is a bare int; go through pandas for a real datetime.
    if isinstance(value, np.datetime64):
        return pd.Timestamp(value)
    return pd.Timedelta(value)


def _summary(length: int, dtype: str, head: Iterable[object]) -> dict[str, Any]:
    return {
        "truncated": True,
        "length": length,
        "dtype": dtype,
        "head": [jsonable(item) for item in head],
    }


def _blob(data: bytes) -> dict[str, Any]:
    return {
        "dtype": "bytes",
        "length": len(data),
        "head_hex": data[:SUMMARY_HEAD_BYTES].hex(),
        "truncated": len(data) > SUMMARY_HEAD_BYTES,
    }
