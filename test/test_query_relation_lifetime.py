"""EXT-56: a temporary source relation must reach the sandbox whole.

DuckDB ends a relation's Arrow stream early, without an error, when the relation is
garbage-collected mid-stream. Before the fix, `query.sql(conn.sql(...), ...)` over
many record batches counted 14,336 of 1,500,000 matching rows.
"""

import gc
import pathlib

import duckdb
import pytest

from bagel_mcp import query

ROWS_PER_FILE = 1_000_000
FILES = 3


@pytest.fixture(scope="module")
def parquet_files(tmp_path_factory: pytest.TempPathFactory) -> list[str]:
    """Many record batches, spread over several files read in parallel."""
    folder = tmp_path_factory.mktemp("ext56")
    paths = []
    for i in range(FILES):
        out = folder / f"f{i}.parquet"
        duckdb.sql(
            f"SELECT range::DOUBLE + {i * ROWS_PER_FILE} AS ts, "
            "CASE WHEN range % 2 = 0 THEN 'b' ELSE 'k' END AS fruit "
            f"FROM range({ROWS_PER_FILE})"
        ).write_parquet(str(out))
        paths.append(str(out))
    return paths


def _source(paths: list[str]) -> duckdb.DuckDBPyRelation:
    """A fresh relation that only the caller's expression holds (a temporary)."""
    return query.connection().sql(
        "SELECT * FROM read_parquet($paths, union_by_name=true, filename='src')",
        params={"paths": paths},
    )


def test_sql_over_a_temporary_source_counts_every_row(parquet_files: list[str]) -> None:
    result = query.sql(_source(parquet_files), "data", "SELECT count(*) FROM data WHERE fruit='b'")
    gc.collect()
    assert result.fetchone() == (FILES * ROWS_PER_FILE // 2,)


def test_sql_stream_over_a_temporary_source_is_whole(parquet_files: list[str]) -> None:
    result = query.sql(_source(parquet_files), "data", "SELECT ts FROM data")
    gc.collect()
    assert sum(batch.num_rows for batch in result.fetch_arrow_reader()) == FILES * ROWS_PER_FILE


def test_predicate_hits_over_a_temporary_source_is_whole(parquet_files: list[str]) -> None:
    hits = query.predicate_hits(_source(parquet_files), "ts", "fruit = 'b'")
    gc.collect()
    assert hits.aggregate("count(*), count(*) FILTER (WHERE hit)").fetchone() == (
        FILES * ROWS_PER_FILE,
        FILES * ROWS_PER_FILE // 2,
    )


def test_reader_feeds_another_relation_whole(parquet_files: list[str]) -> None:
    sandboxed = query.sql(_source(parquet_files), "data", "SELECT ts FROM data")
    copied = query.from_arrow(query.reader(sandboxed))
    del sandboxed
    gc.collect()
    assert copied.aggregate("count(*)").fetchone() == (FILES * ROWS_PER_FILE,)


def test_reader_feeds_a_file_write_whole(parquet_files: list[str], tmp_path: pathlib.Path) -> None:
    """topic_sql's path: sandboxed result -> reader -> ordinary connection -> to_parquet."""
    sandboxed = query.sql(_source(parquet_files), "data", "SELECT ts FROM data")
    out = tmp_path / "result.parquet"
    query.from_arrow(query.reader(sandboxed)).to_parquet(str(out))
    del sandboxed
    gc.collect()
    written = duckdb.sql("SELECT count(*) FROM read_parquet($p)", params={"p": str(out)})
    assert written.fetchone() == (FILES * ROWS_PER_FILE,)
