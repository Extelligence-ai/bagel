"""Convert query results into values the MCP layer can serialize.

`DuckDBPyRelation.to_df()` turns LIST/ARRAY columns (covariance matrices, taxel
grids, image `uint8[] data`) into numpy arrays, masked arrays when they hold NULLs,
and BLOB columns into `bytearray`. pydantic serializes none of those, so a tool that
returns pandas records fails with "Unable to serialize unknown type:
numpy.ndarray". `jsonable` rewrites such values into plain Python ones at the tool
boundary.

An array or list whose cell holds more than `settings.QUERY_MAX_ARRAY_ELEMENTS`
elements in total, counted through nested arrays, lists and struct values (a LIST of
LISTs shares one budget), and every binary blob, come back as a summary (`length`,
`dtype`, the first few flattened elements as `head`, `truncated`) rather than being
dumped into the model's context. Non-finite floats stay floats, so NaN/Inf inside an
array serialize exactly like a NaN/Inf scalar column.
"""

from __future__ import annotations

import datetime
import itertools
from collections.abc import Iterable, Iterator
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
    if isinstance(value, np.ndarray | list | tuple):
        return _sequence(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return _blob(bytes(value))
    if isinstance(value, dict):
        return {key: jsonable(item) for key, item in value.items()}
    if value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, np.datetime64 | np.timedelta64):
        return None if np.isnat(value) else _temporal(value)
    if isinstance(value, np.generic):
        return value.item()
    return value


def _sequence(value: np.ndarray | list | tuple) -> object:
    elements = _elements(value)
    if elements > settings.QUERY_MAX_ARRAY_ELEMENTS:
        typed = isinstance(value, np.ndarray) and value.dtype.kind != "O"
        return {
            "truncated": True,
            "length": elements,
            "dtype": str(value.dtype) if typed else "object",
            "head": [
                jsonable(item) for item in itertools.islice(_leaves(value), SUMMARY_HEAD_ELEMENTS)
            ],
        }
    if isinstance(value, np.ndarray):
        return _array(value)
    return [jsonable(item) for item in value]


def _elements(value: object) -> int:
    """Count the leaf elements in a cell, through nested arrays, lists and structs."""
    if isinstance(value, np.ndarray):
        if value.dtype.kind != "O":
            return int(value.size)
        return sum(_elements(item) for item in value.flat)
    if isinstance(value, list | tuple):
        return sum(_elements(item) for item in value)
    if isinstance(value, dict):
        return max(1, sum(_elements(item) for item in value.values()))
    return 1


def _leaves(value: object) -> Iterator[object]:
    """Yield a sequence's elements flattened through nested arrays and lists."""
    if isinstance(value, np.ndarray) and value.dtype.kind != "O":
        flat = value.ravel()[:SUMMARY_HEAD_ELEMENTS]
        # tolist() maps a masked array's masked (NULL) elements to None.
        yield from flat.tolist() if isinstance(flat, np.ma.MaskedArray) else flat
    elif isinstance(value, np.ndarray | list | tuple):
        for item in value.flat if isinstance(value, np.ndarray) else value:
            yield from _leaves(item)
    else:
        yield value


def _array(array: np.ndarray) -> object:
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


def _blob(data: bytes) -> dict[str, Any]:
    return {
        "dtype": "bytes",
        "length": len(data),
        "head_hex": data[:SUMMARY_HEAD_BYTES].hex(),
        "truncated": len(data) > SUMMARY_HEAD_BYTES,
    }
