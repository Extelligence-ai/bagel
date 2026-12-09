"""bagel.query.v1 handler: answers from local recordings, against a fake gateway."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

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


@pytest.fixture(autouse=True)
def every_file_owned(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests are about answering, not ownership: treat every file as this enrolment's.

    Tests that use the `owners` fixture exercise the real capture-stamp check.
    """
    if "owners" not in request.fixturenames:
        monkeypatch.setattr(
            edge_query,
            "owned_by_current_enrolment",
            lambda files, cancel=None, identity=None, owner=None: (
                {p: edge_query._version(p) for p in files},
                False,
            ),
        )


@pytest.fixture
def owners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Real capture-ownership metadata, with the current enrolment switchable by tests."""
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import capture_metadata

    monkeypatch.setattr(settings, "FLEET_DELIVERY_DIRECTORY", str(tmp_path / "state" / "delivery"))
    monkeypatch.setattr(settings, "ARTIFACT_DIRECTORY", str(tmp_path / "state" / "artifacts"))
    tenants = {
        name: {"tenant_id": name, "robot_id": "robot-1", "installation_id": f"install-{name}"}
        for name in ("tenant-a", "tenant-b")
    }
    state: dict = {"current": tenants["tenant-a"], **tenants}
    monkeypatch.setattr(capture_metadata, "current_owner", lambda: state["current"])
    return state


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

    def snapshot(self) -> SimpleNamespace:
        """Simulate one pinned gateway enrollment."""
        from types import SimpleNamespace

        owner = edge_query._owner(getattr(self, "identity", None)) or {
            "tenant_id": "fixture",
            "robot_id": "fixture",
            "installation_id": "fixture",
        }
        return SimpleNamespace(owner=dict(owner), request=self.request)

    def request(
        self, method: str, route: str, body: dict | None = None, timeout: float = 10
    ) -> dict:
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


def _write(path: Path, sql_values: str, columns: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    duckdb.sql(
        f"COPY (SELECT * FROM (VALUES {sql_values}) t({columns})) TO '{path}' (FORMAT parquet)"
    )


@pytest.mark.parametrize("bad", ["not-an-object", ["blueberry_pick"], 7, True])
def test_bad_queries_block_is_ignored_and_never_breaks_inventory(
    tmp_path: Path, bad: object
) -> None:
    sources = tmp_path / "sources.json"
    sources.write_text(json.dumps({"sources": {}, "queries": bad}))
    assert edge_query.load_queries(sources) == {}
    assert edge_query.capability(sources) is None
    inventory = BagelRuntime(tmp_path / "releases", sources).inventory()
    assert inventory["protocol"] == 2 and "capabilities" not in inventory


def test_inventory_survives_an_unexpected_capability_failure(
    robot: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, sources = robot

    def boom(_: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(edge_query, "capability", boom)
    assert "capabilities" not in BagelRuntime(root / "releases", sources).inventory()


def test_answers_are_fitted_to_contract_limits(robot: tuple[Path, Path]) -> None:
    root, _ = robot
    long_name = root / "recordings" / ("x" * 120) / ("z" * 120) / ("y" * 120 + ".parquet")
    _write(long_name, f"({T0}, 'blueberry', true)", "timestamp, fruit, success")
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "recordings/**/*.parquet"}}
    body = edge_query.fit(edge_query.evaluate(request("b", aggregation="windows"), root, queries))
    assert body["count"] == 1 and len(body["windows"][0]["source"]) <= edge_query.MAX_TEXT
    assert body["windows"][0]["source"].endswith(".parquet")
    huge = {
        **body,
        "windows": [{"t_start": 1.0, "t_end": 1.0, "source": "s" * 900, "evidence": "e" * 900}]
        * 50,
    }
    fitted = edge_query.fit(huge)
    assert len(json.dumps(fitted).encode()) <= 32 * 1024 and fitted["count"] == 1
    assert all(len(w["source"]) <= 300 and len(w["evidence"]) <= 300 for w in fitted["windows"])


def test_glob_characters_in_file_names_are_not_re_expanded(tmp_path: Path) -> None:
    rows = ", ".join(f"({T0 + i}, 'blueberry', true)" for i in range(10))
    _write(tmp_path / "rec" / "a.parquet", rows, "timestamp, fruit, success")
    _write(
        tmp_path / "rec" / "[ab].parquet", f"({T0}, 'blueberry', true)", "timestamp, fruit, success"
    )
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}}
    body = edge_query.evaluate(request("b"), tmp_path, queries)
    assert body["status"] == "answered" and body["count"] == 11  # not 10 + 10 re-globbed


def test_a_data_column_named_filename_does_not_break_answers(tmp_path: Path) -> None:
    _write(
        tmp_path / "rec" / "p.parquet",
        f"({T0}, 'blueberry', true, 'cam0.jpg')",
        "timestamp, fruit, success, filename",
    )
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}}
    body = edge_query.evaluate(request("b", aggregation="windows"), tmp_path, queries)
    assert body["status"] == "answered" and body["count"] == 1
    assert body["windows"][0]["source"] == "rec/p.parquet"


def test_deadline_comes_from_the_gateway_budget_not_the_robot_clock() -> None:
    skewed = request(deadline_s=8)
    hour = timedelta(hours=1)
    for key in ("issued_at", "deadline"):  # gateway clock an hour behind the robot's
        skewed[key] = (datetime.fromisoformat(skewed[key]) - hour).isoformat()
    assert edge_query.local_deadline(skewed, received=100.0) == pytest.approx(108.0)
    assert edge_query.local_deadline(request(deadline_s=999), received=0.0) == 30.0


class SlowGateway(Gateway):
    """The first answer post hangs until its timeout; others return at once."""

    def __init__(self, queries: list) -> None:
        super().__init__(queries)
        self.timeouts: list[float] = []

    def request(
        self, method: str, route: str, body: dict | None = None, timeout: float = 10
    ) -> dict:
        if method == "POST":
            self.timeouts.append(timeout)
            if body and body["query_id"] == "q_aaaaaaaaaaaa":
                import time as _time

                _time.sleep(timeout)
                raise httpx.ReadTimeout("slow")
        return super().request(method, route, body)


def test_one_slow_answer_never_blocks_the_others(robot: tuple[Path, Path]) -> None:
    import time as _time

    root, sources = robot
    slow, fast = request(deadline_s=2), request(deadline_s=2)
    slow["query_id"], fast["query_id"] = "q_aaaaaaaaaaaa", "q_bbbbbbbbbbbb"
    gateway = SlowGateway([slow, fast])
    started = _time.monotonic()
    assert edge_query.QueryLoop(gateway, root, sources).poll_once() == 1
    assert _time.monotonic() - started < 3.5  # bounded by the 2 s deadline, not 10 s timeouts
    assert [a["query_id"] for a in gateway.answers] == ["q_bbbbbbbbbbbb"]
    assert max(gateway.timeouts) <= 2.0  # each post bounded by the time left


def test_non_string_deadline_is_dropped_not_raised() -> None:
    bad = {**request(), "deadline": 12345}
    assert edge_query.valid_request(bad) is False


SLOW_WHERE = "fruit = 'blueberry' AND (SELECT sum(range) FROM range(20000000000)) > 0"


def test_slow_evaluation_is_interrupted_and_never_blocks_the_batch(
    robot: tuple[Path, Path],
) -> None:
    import time as _time

    root, sources = robot
    config = json.loads(sources.read_text())
    config["queries"]["slow_pick"] = {**QUERIES["blueberry_pick"], "where": SLOW_WHERE}
    sources.write_text(json.dumps(config))
    slow, fast = request("slow_pick", deadline_s=3), request(deadline_s=3)
    slow["query_id"], fast["query_id"] = "q_aaaaaaaaaaaa", "q_bbbbbbbbbbbb"
    gateway = Gateway([slow, fast])
    started = _time.monotonic()
    assert edge_query.QueryLoop(gateway, root, sources).poll_once() == 2
    assert _time.monotonic() - started < 4.5  # bounded by the 3 s deadline
    answers = {a["query_id"]: a for a in gateway.answers}
    assert (
        answers["q_bbbbbbbbbbbb"]["status"] == "answered"
        and answers["q_bbbbbbbbbbbb"]["count"] == 4
    )
    assert answers["q_aaaaaaaaaaaa"]["status"] == "error"
    assert answers["q_aaaaaaaaaaaa"]["errors"] == ["evaluation timed out"]


def test_only_needed_columns_are_scanned(tmp_path: Path) -> None:
    _write(
        tmp_path / "rec" / "p.parquet",
        f"({T0}, 'blueberry', true, repeat('x', 100000), 1)",
        "timestamp, fruit, success, payload, unused",
    )
    entry = {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}
    scan = edge_query.Scan([tmp_path / "rec" / "p.parquet"], entry)
    assert scan.columns == ["timestamp", "fruit", "success"]  # payload/unused never read
    assert scan.relation().columns == ["timestamp", "fruit", "success"]
    assert scan.relation(source=True).columns == [
        "timestamp",
        "fruit",
        "success",
        scan.source_column,
    ]
    assert scan.relation([scan.time_column]).columns == ["timestamp"]  # the span streams one column
    assert scan.filter_columns == ["timestamp", "fruit", "success"]
    quoted = {**entry, "where": '"fruit" = \'blueberry\' AND "success"', "evidence": None}
    assert edge_query.needed_columns(["timestamp", "fruit", "success", "payload"], quoted) == [
        "timestamp",
        "fruit",
        "success",
    ]


def test_type_change_in_an_unused_column_does_not_break_the_count(tmp_path: Path) -> None:
    _write(
        tmp_path / "rec" / "a.parquet",
        f"({T0}, 'blueberry', true, 1)",
        "timestamp, fruit, success, extra",
    )
    _write(
        tmp_path / "rec" / "b.parquet",
        f"({T0 + 1}, 'blueberry', true, 'text')",
        "timestamp, fruit, success, extra",
    )
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}}
    body = edge_query.evaluate(request("b"), tmp_path, queries)
    assert body["status"] == "answered" and body["count"] == 2


@pytest.mark.parametrize("name", ["star*.parquet", "q?.parquet", "b]x.parquet"])
def test_every_glob_character_is_read_literally(tmp_path: Path, name: str) -> None:
    rows = ", ".join(f"({T0 + i}, 'blueberry', true)" for i in range(10))
    _write(tmp_path / "rec" / "a.parquet", rows, "timestamp, fruit, success")
    _write(tmp_path / "rec" / name, f"({T0}, 'blueberry', true)", "timestamp, fruit, success")
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}}
    assert edge_query.evaluate(request("b"), tmp_path, queries)["count"] == 11


def test_counts_are_exact_over_many_record_batches(tmp_path: Path) -> None:
    """More rows than one stream batch: every row must reach the sandboxed count."""
    for i in range(3):
        out = tmp_path / "rec" / f"f{i}.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        duckdb.sql(
            f"COPY (SELECT range::DOUBLE + {i * 1e6} AS timestamp, "
            "CASE WHEN range % 2 = 0 THEN 'blueberry' ELSE 'kiwi' END AS fruit, true AS success "
            f"FROM range(100000)) TO '{out}' (FORMAT parquet)"
        )
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}}
    body = edge_query.evaluate(request("b", aggregation="windows"), tmp_path, queries)
    assert body["count"] == 150000 and len(body["windows"]) == 50
    assert body["coverage"]["to"] == _iso(2e6 + 99999)


def test_scan_is_lazy_sql_with_an_inline_literal_file_list(tmp_path: Path) -> None:
    """No bound parameters, and nothing is read when a relation is built: a file
    rewritten after `relation()` is seen with its new contents when streamed."""
    path = tmp_path / "rec" / "[a] b.parquet"
    _write(path, f"({T0}, 'blueberry', true)", "timestamp, fruit, success")
    entry = {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}
    scan = edge_query.Scan([path], entry)
    assert "$" not in scan.sql and "[[]a[]] b.parquet" in scan.sql
    assert edge_query._sql_list(["it's"]) == "['it''s']"  # quotes are doubled, never injected
    built = scan.relation()  # an eager relation would capture one row here
    rows = ", ".join(f"({T0 + i}, 'blueberry', true)" for i in range(3))
    _write(path, rows, "timestamp, fruit, success")
    assert built.aggregate("count(*)").fetchone() == (3,)


def _evaluate_threads() -> set[int]:
    import threading

    return {t.ident for t in threading.enumerate() if t.name == "edge-evaluate" and t.ident}


SYNC_TIMEOUT = 10.0  # bounds every wait below, so a regression fails instead of hanging


def test_cancel_between_statements_when_no_statement_is_running(
    robot: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget ends in the gap between two statements (here: the bind of the
    count's relation). An interrupt alone is lost there; the cancel flag checked
    right before the statement stops the slow count from running at all.

    Explicit synchronization, not wall-clock timing: the budget expires exactly when
    the worker has reached the second bind (the gap), and that bind returns only once
    evaluate_bounded has set its cancel flag and returned, so its repeated interrupts
    are over before the count could start (an interrupt cannot be what stops it).
    Under load the first statement may be slow; that no longer decides which gap the
    cancellation lands in.
    """
    import threading
    import time as _time
    import types

    root, sources = robot
    queries = {"slow": {**QUERIES["blueberry_pick"], "where": SLOW_WHERE}}
    real_relation = edge_query.Scan.relation
    calls = []
    in_gap = threading.Event()  # the worker is between the span and the count
    cancels: list[threading.Event] = []  # evaluate_bounded's own cancel flag
    released_by_cancel = []
    returned = threading.Event()  # evaluate_bounded is done interrupting

    class RecordedEvent(threading.Event):
        def __init__(self) -> None:
            super().__init__()
            cancels.append(self)

    class GapThread(threading.Thread):
        budget_spent = False

        def join(self, timeout: float | None = None) -> None:
            if not GapThread.budget_spent:  # the budget wait: it ends in the gap
                GapThread.budget_spent = True
                in_gap.wait(SYNC_TIMEOUT)
                return
            super().join(timeout)

    def second_bind_waits_for_cancel(self, columns=None, *, source=False):  # noqa: ANN001, ANN202
        calls.append(columns)
        if len(calls) == 2:  # after the span ran, before the count starts
            in_gap.set()
            released_by_cancel.append(cancels[0].wait(SYNC_TIMEOUT))
            returned.wait(SYNC_TIMEOUT)
        return real_relation(self, columns, source=source)

    shim = types.SimpleNamespace(Thread=GapThread, Event=RecordedEvent)
    monkeypatch.setattr(edge_query, "threading", shim)
    monkeypatch.setattr(edge_query.Scan, "relation", second_bind_waits_for_cancel)
    before = _evaluate_threads()
    body = edge_query.evaluate_bounded(request("slow"), root, queries, budget=0.3)
    returned.set()
    gap_reached = _time.monotonic()
    assert in_gap.is_set()  # the budget really ended between the two statements
    assert body["errors"] == ["evaluation timed out"]
    ours = [t for t in threading.enumerate() if t.ident in _evaluate_threads() - before]
    for thread in ours:
        thread.join(SYNC_TIMEOUT)  # the slow count never starts, so this worker ends
    assert not any(t.is_alive() for t in ours)
    assert released_by_cancel == [True]  # the second bind ran, after the cancel flag
    assert len(calls) == 2  # the count statement was never issued
    # Ending promptly once cancelled: no slow count ran in the gap's wake.
    assert _time.monotonic() - gap_reached < SYNC_TIMEOUT


def test_where_with_columns_selector_is_refused_clearly(robot: tuple[Path, Path]) -> None:
    root, _ = robot
    queries = {"b": {**QUERIES["blueberry_pick"], "where": "COLUMNS('^fru') = 'blueberry'"}}
    body = edge_query.evaluate(request("b"), root, queries)
    assert body["status"] == "error"
    assert body["errors"] == ["where must name its columns directly; COLUMNS() is not supported"]


@pytest.mark.parametrize(
    "name",
    [
        "it's.parquet",
        "back\\slash[1].parquet",
        "b\\[a].parquet",
        "new\nline.parquet",
        "x'] -- .parquet",
    ],
)
def test_awkward_file_names_read_exactly_their_own_file(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import tempfile

    # Aliases go to a temp directory of this test's own (restored after the test):
    # the machine-wide one is shared with every concurrent pytest process.
    own_temp = tmp_path / "temp"
    own_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(own_temp))
    base = tmp_path / "base.parquet"
    _write(base, f"({T0}, 'blueberry', true)", "timestamp, fruit, success")
    (tmp_path / "rec").mkdir(exist_ok=True)
    shutil.copy(base, tmp_path / "rec" / name)
    rows = ", ".join(f"({T0 + i}, 'blueberry', true)" for i in range(10))
    _write(tmp_path / "rec" / "plain.parquet", rows, "timestamp, fruit, success")
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*.parquet"}}
    body = edge_query.evaluate(request("b", aggregation="windows"), tmp_path, queries)
    assert body["status"] == "answered" and body["count"] == 11
    assert f"rec/{name}" in {w["source"] for w in body["windows"]}
    assert not list(own_temp.glob("bagel-edge-query-*"))  # aliases cleaned up


def test_no_budget_left_means_no_evaluation(robot: tuple[Path, Path]) -> None:
    root, sources = robot
    body = edge_query.evaluate_bounded(request(), root, edge_query.load_queries(sources), budget=0)
    assert body["status"] == "error" and body["errors"] == ["evaluation timed out"]


def _stamp_all(root: Path, owner: dict | None) -> None:
    from bagel_mcp.sink.publish import capture_metadata

    for path in root.glob("releases/**/*.parquet"):
        capture_metadata.stamp(path, owner)


def test_re_enrolment_never_answers_from_the_previous_tenants_recordings(
    robot: tuple[Path, Path], owners: dict
) -> None:
    root, sources = robot
    queries = edge_query.load_queries(sources)
    _stamp_all(root, owners["tenant-a"])
    assert edge_query.evaluate(request(), root, queries)["count"] == 4
    owners["current"] = owners["tenant-b"]  # re-enrolled: tenant A's parquet is retained
    assert edge_query.evaluate(request(), root, queries)["status"] == "no_data"
    new = root / "releases" / "rev9" / "artifacts" / "pick-9.parquet"
    _write(new, f"({T0 + 900}, 'blueberry', true)", "timestamp, fruit, success")
    from bagel_mcp.sink.publish import capture_metadata

    capture_metadata.stamp(new, owners["tenant-b"])
    body = edge_query.evaluate(request(aggregation="windows"), root, queries)
    assert body["count"] == 1 and body["coverage"]["recordings"] == 1
    assert [w["source"] for w in body["windows"]] == ["releases/rev9/artifacts/pick-9.parquet"]


def test_unstamped_rewritten_or_unenrolled_recordings_are_not_answered(
    robot: tuple[Path, Path], owners: dict
) -> None:
    root, sources = robot
    queries = edge_query.load_queries(sources)
    assert edge_query.evaluate(request(), root, queries)["status"] == "no_data"  # unstamped
    _stamp_all(root, owners["tenant-a"])
    rewritten = root / "releases" / "rev1" / "artifacts" / "pick-1.parquet"
    _write(rewritten, f"({T0 + 100}, 'blueberry', true)", "timestamp, fruit, success")
    assert edge_query.evaluate(request(), root, queries)["count"] == 2  # only rev0 still stamped
    owners["current"] = None
    assert edge_query.evaluate(request(), root, queries)["status"] == "no_data"


def test_window_starting_before_the_first_recording_is_not_complete(
    robot: tuple[Path, Path],
) -> None:
    root, sources = robot
    queries = edge_query.load_queries(sources)
    early = edge_query.evaluate(request(since=_iso(T0 - 3600), until=_iso(T0 + 50)), root, queries)
    assert early["status"] == "answered" and early["coverage"]["complete"] is False
    covered = edge_query.evaluate(request(since=_iso(T0), until=_iso(T0 + 50)), root, queries)
    assert covered["coverage"]["complete"] is True


def test_mixed_parquet_and_csv_files_are_refused_not_read_as_csv(tmp_path: Path) -> None:
    _write(
        tmp_path / "rec" / "a.parquet", f"({T0}, 'blueberry', true)", "timestamp, fruit, success"
    )
    (tmp_path / "rec" / "b.csv").write_text(f"timestamp,fruit,success\n{T0 + 1},blueberry,true\n")
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*"}}
    body = edge_query.evaluate(request("b"), tmp_path, queries)
    assert body["status"] == "error" and body["count"] is None
    assert "Parquet and CSV" in body["errors"][0]
    csv_only = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*.csv"}}
    assert edge_query.evaluate(request("b"), tmp_path, csv_only)["count"] == 1


def test_unattributed_recordings_make_coverage_incomplete(
    robot: tuple[Path, Path], owners: dict
) -> None:
    root, sources = robot
    queries = edge_query.load_queries(sources)
    from bagel_mcp.sink.publish import capture_metadata

    capture_metadata.stamp(root / "releases" / "rev0" / "artifacts" / "pick-0.parquet", None)
    capture_metadata.stamp(
        root / "releases" / "rev1" / "artifacts" / "pick-1.parquet", owners["tenant-a"]
    )
    window = request(since=_iso(T0 + 100), until=_iso(T0 + 101))
    assert edge_query.evaluate(window, root, queries)["coverage"]["complete"] is False
    capture_metadata.stamp(  # a validly foreign file is skipped without doubting coverage
        root / "releases" / "rev0" / "artifacts" / "pick-0.parquet", owners["tenant-b"]
    )
    assert edge_query.evaluate(window, root, queries)["coverage"]["complete"] is True


def test_answers_are_scoped_to_the_channels_identity_not_settings(
    robot: tuple[Path, Path], owners: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from bagel_mcp.sink.publish import identity as fleet_identity

    root, sources = robot
    _stamp_all(root, owners["tenant-a"])
    owners["current"] = owners["tenant-b"]  # settings say B; the channel authenticates as A
    enrolled = {
        tmp_path / "id-a": SimpleNamespace(
            tenant="tenant-a", robot_id="robot-1", installation_id="install-tenant-a"
        )
    }
    monkeypatch.setattr(fleet_identity, "load_identity", lambda d: enrolled[Path(d)])
    gateway = Gateway([request()])
    gateway.identity = tmp_path / "id-a" / "identity.yaml"
    loop = edge_query.QueryLoop(gateway, root, sources)
    assert loop.poll_once() == 1 and gateway.answers[0]["count"] == 4


def test_a_file_replaced_during_evaluation_is_not_answered(
    robot: tuple[Path, Path], owners: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, sources = robot
    _stamp_all(root, owners["tenant-a"])
    real = edge_query._count_scan

    def swap(*args: object) -> dict:
        body = real(*args)
        _write(  # replaced between the ownership check and the end of the scan
            root / "releases" / "rev1" / "artifacts" / "pick-1.parquet",
            f"({T0 + 100}, 'blueberry', true)",
            "timestamp, fruit, success",
        )
        return body

    monkeypatch.setattr(edge_query, "_count_scan", swap)
    body = edge_query.evaluate(request(), root, edge_query.load_queries(sources))
    assert body["status"] == "error" and body["count"] is None
    assert "changed during evaluation" in body["errors"][0]


def test_format_check_applies_to_the_files_actually_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "rec").mkdir()
    (tmp_path / "rec" / "a-old.csv").write_text(f"timestamp,fruit,success\n{T0},blueberry,true\n")
    _write(
        tmp_path / "rec" / "b.parquet",
        f"({T0 + 1}, 'blueberry', true)",
        "timestamp, fruit, success",
    )
    monkeypatch.setattr(edge_query, "MAX_FILES", 1)
    queries = {"b": {**QUERIES["blueberry_pick"], "files": "rec/*"}}
    body = edge_query.evaluate(request("b"), tmp_path, queries)
    assert body["status"] == "answered" and body["count"] == 1
    assert body["coverage"]["complete"] is False


def test_query_evaluation_keeps_polled_owner_in_shared_root(
    robot: tuple[Path, Path], owners: dict
) -> None:
    """C2/C3: changing disk owner must not redirect evaluation to its recordings."""
    root, sources = robot
    _stamp_all(root, owners["tenant-a"])
    gateway = Gateway([request()])
    snapshot = gateway.snapshot
    original = gateway.request

    def change_after_poll(
        method: str, route: str, body: dict | None = None, timeout: float = 10
    ) -> dict:
        response = original(method, route, body, timeout)
        if method == "GET":
            owners["current"] = owners["tenant-b"]
        return response

    gateway.request = change_after_poll
    pinned = snapshot()
    pinned.request = change_after_poll
    gateway.snapshot = lambda: pinned
    loop = edge_query.QueryLoop(gateway, root, sources)
    assert loop.poll_once() == 1
    assert gateway.answers[0]["count"] == 4  # evaluation stays A, never current B


def test_query_identity_change_before_post_discards_answer(
    robot: tuple[Path, Path], owners: dict
) -> None:
    from types import SimpleNamespace

    from bagel_mcp.sink.publish.delivery.edge_query import QueryIdentityChangedError

    root, sources = robot
    _stamp_all(root, owners["tenant-a"])
    gateway = Gateway([request()])

    def request_pinned(
        method: str, route: str, body: dict | None = None, timeout: float = 10
    ) -> dict:
        if method == "POST":
            raise QueryIdentityChangedError("replaced")
        return gateway.request(method, route, body, timeout)

    gateway.snapshot = lambda: SimpleNamespace(
        owner=dict(owners["tenant-a"]), request=request_pinned
    )
    loop = edge_query.QueryLoop(gateway, root, sources)
    assert loop.poll_once() == 0
    assert not loop.answered and not gateway.answers


def test_post_lock_timeout_is_bounded_and_does_not_abort_batch(robot: tuple[Path, Path]) -> None:
    import time
    from types import SimpleNamespace

    from filelock import Timeout

    root, sources = robot
    loop = edge_query.QueryLoop(SimpleNamespace(), root, sources)

    def request(*args: object, **kwargs: object) -> None:
        raise Timeout("fixture-enrollment-lock")

    try:
        assert not loop._post({}, time.monotonic() + 0.02, SimpleNamespace(request=request))
    finally:
        loop.pool.shutdown()


def test_run_records_never_count_as_recordings_or_mark_answers_incomplete(
    robot: tuple[Path, Path], owners: dict
) -> None:
    """A broad glob over releases must skip `_runs`, before the ownership check."""
    root, sources = robot
    _stamp_all(root, owners["tenant-a"])
    records = root / "releases" / "rev0" / "artifacts" / "_runs"
    records.mkdir()
    # Unstamped by design: run records are never capture recordings.
    duckdb.sql(
        f"COPY (SELECT {T0} AS timestamp, 'blueberry' AS fruit, true AS success) "
        f"TO '{records / 'manifest.outputs.parquet'}' (FORMAT parquet)"
    )
    (records / "record.json").write_text("{}")
    queries = {**edge_query.load_queries(sources)}
    queries["blueberry_pick"] = {**queries["blueberry_pick"], "files": "releases/**/*.parquet"}
    body = edge_query.evaluate(request(), root, queries)
    assert body["status"] == "answered" and body["count"] == 4
    assert body["coverage"]["recordings"] == 2 and body["coverage"]["complete"] is True


def test_a_symlink_into_run_records_is_skipped(robot: tuple[Path, Path], owners: dict) -> None:
    root, sources = robot
    _stamp_all(root, owners["tenant-a"])
    records = root / "releases" / "rev0" / "artifacts" / "_runs"
    records.mkdir()
    target = records / "hidden.parquet"
    duckdb.sql(
        f"COPY (SELECT {T0} AS timestamp, 'blueberry' AS fruit, true AS success) "
        f"TO '{target}' (FORMAT parquet)"
    )
    (root / "releases" / "rev0" / "artifacts" / "alias.parquet").symlink_to(target)
    body = edge_query.evaluate(request(), root, edge_query.load_queries(sources))
    assert body["count"] == 4 and body["coverage"]["complete"] is True
