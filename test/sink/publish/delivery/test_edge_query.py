"""bagel.query.v1 handler: answers from local recordings, against a fake gateway."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb
import httpx
import pytest

from bagel_mcp.sink.publish.delivery import edge_query
from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime

T0 = 1_765_000_000.0  # epoch seconds of the first recorded pick
QUERIES = {
    "blueberry_pick": {
        "files": "releases/**/artifacts/**/*.parquet",
        "where": "fruit = 'blueberry' AND success",
        "time_field": "timestamp",
        "evidence": "fruit",
    }
}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def request(
    name: str = "blueberry_pick",
    since: str | None = None,
    until: str | None = None,
    aggregation: str = "count",
    deadline_s: int = 30,
) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "schema": edge_query.SCHEMA,
        "query_id": "q_0123456789ab",
        "issued_at": now.isoformat(),
        "deadline": (now + timedelta(seconds=deadline_s)).isoformat(),
        "question": "how many blueberries have robots picked?",
        "query": {
            "subject": {"kind": "tag", "name": name},
            "window": {"since": since, "until": until},
            "aggregation": aggregation,
            "max_windows": 50,
        },
    }


@pytest.fixture
def robot(tmp_path: Path) -> tuple[Path, Path]:
    """A delivery directory with two Parquet captures and a sources file with queries."""
    for n, rows in enumerate(
        [
            [("blueberry", True), ("strawberry", True), ("blueberry", False), ("blueberry", True)],
            [("blueberry", True), ("blueberry", True)],
        ]
    ):
        out = tmp_path / "releases" / f"rev{n}" / "artifacts" / f"pick-{n}.parquet"
        out.parent.mkdir(parents=True)
        values = ", ".join(
            f"({T0 + 100 * n + i}, '{fruit}', {str(ok).lower()})"
            for i, (fruit, ok) in enumerate(rows)
        )
        duckdb.sql(
            f"COPY (SELECT * FROM (VALUES {values}) t(timestamp, fruit, success)) "
            f"TO '{out}' (FORMAT parquet)"
        )
    sources = tmp_path / "sources.json"
    sources.write_text(json.dumps({"sources": {}, "queries": QUERIES}))
    return tmp_path, sources


def test_counts_blueberry_picks_with_coverage(robot: tuple[Path, Path]) -> None:
    root, sources = robot
    body = edge_query.evaluate(request(), root, edge_query.load_queries(sources))
    assert body["status"] == "answered" and body["count"] == 4
    assert body["coverage"]["recordings"] == 2 and body["coverage"]["complete"] is True
    assert body["coverage"]["from"] == _iso(T0)


def test_window_bounds_and_windows_aggregation(robot: tuple[Path, Path]) -> None:
    root, sources = robot
    queries = edge_query.load_queries(sources)
    since = edge_query.evaluate(request(since=_iso(T0 + 50)), root, queries)
    assert since["count"] == 2
    body = edge_query.evaluate(request(aggregation="windows", until=_iso(T0 + 50)), root, queries)
    assert body["count"] == 2
    assert [w["t_start"] for w in body["windows"]] == [T0, T0 + 3]
    assert body["windows"][0]["source"] == "releases/rev0/artifacts/pick-0.parquet"
    assert body["windows"][0]["evidence"] == "fruit=blueberry"


def test_no_data_unsupported_and_error_are_honest(robot: tuple[Path, Path], tmp_path: Path) -> None:
    root, sources = robot
    queries = edge_query.load_queries(sources)
    assert edge_query.evaluate(request("strawberry_pick"), root, queries)["status"] == "unsupported"
    event = request()
    event["query"]["subject"]["kind"] = "event"
    assert edge_query.evaluate(event, root, queries)["status"] == "unsupported"
    empty = tmp_path / "empty"
    empty.mkdir()
    no_data = edge_query.evaluate(request(), empty, queries)
    assert no_data["status"] == "no_data" and no_data["count"] is None
    broken = {"blueberry_pick": {**queries["blueberry_pick"], "where": "no_such_column = 1"}}
    failed = edge_query.evaluate(request(), root, broken)
    assert failed["status"] == "error" and failed["count"] is None and failed["errors"]
    sneaky = {
        "blueberry_pick": {**queries["blueberry_pick"], "where": "1=1; COPY data TO '/tmp/x'"}
    }
    assert edge_query.evaluate(request(), root, sneaky)["status"] == "error"


def test_config_rejects_paths_outside_the_delivery_directory(tmp_path: Path) -> None:
    sources = tmp_path / "sources.json"
    sources.write_text(
        json.dumps(
            {
                "queries": {
                    "a": {"files": "/etc/*", "time_field": "timestamp"},
                    "b": {"files": "../other/*.parquet", "time_field": "timestamp"},
                    "c": {"files": "x/*.parquet", "time_field": "ts; DROP"},
                    "d": {"files": "x/*.parquet", "time_field": "timestamp"},
                }
            }
        )
    )
    assert list(edge_query.load_queries(sources)) == ["d"]


def test_inventory_advertises_capability_only_when_configured(
    robot: tuple[Path, Path], tmp_path: Path
) -> None:
    root, sources = robot
    inventory = BagelRuntime(root / "releases", sources).inventory()
    assert inventory["capabilities"] == {edge_query.SCHEMA: {"tags": ["blueberry_pick"]}}
    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps({"sources": {}}))
    assert "capabilities" not in BagelRuntime(root / "releases", plain).inventory()


class Gateway:
    """Fake mTLS control gateway speaking bagel.query.v1."""

    def __init__(self, queries: list, answer_codes: tuple = ()) -> None:
        self.queries, self.answers, self.codes = queries, [], list(answer_codes)

    def request(self, method: str, route: str, body: dict | None = None) -> dict:
        if method == "GET":
            assert route == "queries"
            return {"schema": edge_query.SCHEMA, "queries": self.queries}
        assert (method, route) == ("POST", "queries/answer")
        if self.codes:
            code = self.codes.pop(0)
            response = httpx.Response(
                code, request=httpx.Request("POST", "https://gw/v1/control/queries/answer")
            )
            raise httpx.HTTPStatusError("refused", request=response.request, response=response)
        self.answers.append(body)
        return {"accepted": True, "duplicate": False}


def test_loop_answers_retries_503_and_never_twice(robot: tuple[Path, Path]) -> None:
    root, sources = robot
    gateway = Gateway([request(), {"schema": "other", "query_id": "q_x"}], answer_codes=(503,))
    loop = edge_query.QueryLoop(gateway, root, sources)
    assert loop.poll_once() == 1
    assert len(gateway.answers) == 1 and gateway.answers[0]["count"] == 4
    assert loop.poll_once() == 0  # already answered, even if re-delivered


def test_loop_drops_late_queries_and_treats_409_as_final(robot: tuple[Path, Path]) -> None:
    root, sources = robot
    late = request(deadline_s=-1)
    gateway = Gateway([late])
    assert edge_query.QueryLoop(gateway, root, sources).poll_once() == 0
    assert gateway.answers == []
    refused = Gateway([request()], answer_codes=(409,))
    loop = edge_query.QueryLoop(refused, root, sources)
    loop.poll_once()
    assert refused.answers == [] and loop.poll_once() == 0
