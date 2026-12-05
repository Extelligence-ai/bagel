"""Answer fleet questions on the robot: the `bagel.query.v1` handler.

Contract: the fleet control plane's edge-query spec. The cloud grounds a question to a
named subject, a time window and an aggregation; this robot answers from its
own recorded files and posts only counts, window bounds and short evidence.
File contents never leave the robot.

What a name means is decided locally, never by the cloud: the administrator-owned
delivery sources file maps each advertised name to recorded files and a filter:

    "queries": {
      "blueberry_pick": {
        "files": "releases/**/artifacts/**/*.parquet",
        "where": "fruit = 'blueberry' AND success",
        "time_field": "timestamp",
        "evidence": "fruit"
      }
    }

`files` is a glob relative to the delivery state directory. `where` is applied
through `bagel_mcp.query.sql`, the sandboxed SELECT-only connection. `time_field`
holds epoch seconds and bounds the request window.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    import duckdb

Json = dict[str, Any]

log = logging.getLogger("fleet-edge-query")

SCHEMA = "bagel.query.v1"
NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
QUERY_ID = re.compile(r"^q_[0-9a-f]{12,32}$")
MAX_WINDOWS = 50
MAX_FILES = 2000
POLL_SECONDS = 1.0
MAX_REMEMBERED = 1000
FIRST_SERVER_ERROR = 500
MAX_TEXT = 300  # contract limit for window source / evidence / error strings
MAX_BODY_BYTES = 32 * 1024 - 512  # the gateway refuses bodies over 32 KiB (413)
MAX_DEADLINE_SECONDS = 30.0
TRANSPORT_TIMEOUT = 10.0
SOURCE_COLUMN = "__bagel_edge_source__"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps need a UTC offset")
    return parsed


def _deadline(request: Json) -> datetime:
    deadline = _parse(request["deadline"])
    if deadline is None:
        raise ValueError("a query needs a deadline")
    return deadline


def load_queries(sources: Path | str) -> Json:
    """Return validated `queries` entries from the local sources file ({} when absent)."""
    try:
        config = json.loads(Path(sources).read_text())
    except (OSError, ValueError):
        return {}
    raw = config.get("queries") if isinstance(config, dict) else None
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        log.warning("Ignoring edge query config: 'queries' must be an object")
        return {}
    out = {}
    for name, entry in raw.items():
        if not (isinstance(name, str) and NAME.fullmatch(name) and isinstance(entry, dict)):
            log.warning("Ignoring invalid edge query entry")
            continue
        files, where, field = (
            entry.get("files"),
            entry.get("where", "true"),
            entry.get("time_field"),
        )
        evidence = entry.get("evidence")
        if not (
            isinstance(files, str)
            and files
            and not Path(files).is_absolute()
            and ".." not in Path(files).parts
        ):
            continue
        if not isinstance(where, str) or not (
            isinstance(field, str) and IDENTIFIER.fullmatch(field)
        ):
            continue
        if evidence is not None and not (
            isinstance(evidence, str) and IDENTIFIER.fullmatch(evidence)
        ):
            continue
        out[name] = {"files": files, "where": where, "time_field": field, "evidence": evidence}
    return out


def capability(sources: Path | str) -> Json | None:
    """Return the inventory advertisement, or None when no queries are configured."""
    try:
        names = sorted(load_queries(sources))
    except Exception as exc:  # a bad config never breaks inventory or the capture tick
        log.warning("Edge query config unreadable: %s", type(exc).__name__)
        return None
    return {"tags": names[:256]} if names else None


def _answer(request: Json, status: str, **fields: object) -> Json:
    body = {
        "schema": SCHEMA,
        "query_id": request["query_id"],
        "status": status,
        "count": None,
        "windows": [],
        "coverage": {"from": None, "to": None, "recordings": 0, "complete": False},
        "errors": [],
        "answered_at": _now().isoformat(),
    }
    body.update(fields)
    body["errors"] = [str(e)[:300] for e in body["errors"]][:8]
    return body


def _clip(text: str) -> str:
    """Keep the meaningful end of a path-like string within the contract limit."""
    return text if len(text) <= MAX_TEXT else "…" + text[-(MAX_TEXT - 1) :]


def fit(body: Json) -> Json:
    """Clamp an answer to the contract's limits so the gateway never refuses it (400/413).

    Strings are clipped to 300 characters; if the body is still over the size
    cap, windows are dropped from the end (the count and coverage are kept).
    """
    body = dict(body)
    body["errors"] = [str(e)[:MAX_TEXT] for e in body.get("errors") or []][:8]
    body["windows"] = [
        {
            **w,
            "source": _clip(str(w["source"])) or "?",
            "evidence": str(w.get("evidence", ""))[:MAX_TEXT],
        }
        for w in (body.get("windows") or [])[:MAX_WINDOWS]
    ]
    while body["windows"] and len(json.dumps(body).encode()) > MAX_BODY_BYTES:
        body["windows"] = body["windows"][: len(body["windows"]) // 2]
    return body


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()


def evaluate(request: Json, root: Path | str, queries: Json) -> Json:
    """Answer one validated request from local recordings. Never raises."""
    try:
        query = request["query"]
        subject, window = query["subject"], query["window"]
        if subject["kind"] != "tag" or query["aggregation"] not in ("count", "windows"):
            return _answer(
                request, "unsupported", errors=["only tag count/windows queries are supported"]
            )
        entry = queries.get(subject["name"])
        if entry is None:
            return _answer(
                request, "unsupported", errors=[f"{subject['name']} is not indexed on this robot"]
            )
        since, until = _parse(window.get("since")), _parse(window.get("until"))
        root = Path(root).resolve()
        files = sorted(
            p for p in root.glob(entry["files"]) if p.is_file() and p.resolve().is_relative_to(root)
        )
        if not files:
            return _answer(request, "no_data")
        complete = len(files) <= MAX_FILES
        files = files[-MAX_FILES:]
        return _count(request, query, entry, files, root, since, until, complete)
    except Exception as exc:
        log.warning("Edge query evaluation failed: %s", type(exc).__name__)
        return _answer(request, "error", errors=[f"evaluation failed: {type(exc).__name__}"])


def _table(files: list[Path]) -> tuple[Any, str]:
    """Read exactly these resolved files, with no glob re-expansion of their names.

    Names such as `[ab].parquet` are read as-is. Each row is tagged with its file
    in a column no data column uses, so a data column such as `filename` is fine.
    """
    import pyarrow as pa
    import pyarrow.csv as pa_csv
    import pyarrow.parquet as pq

    tables = [pq.read_table(p) if p.suffix == ".parquet" else pa_csv.read_csv(p) for p in files]
    names = {n for t in tables for n in t.column_names}
    column = SOURCE_COLUMN
    while column in names:
        column += "_"
    tagged = [
        t.append_column(column, pa.array([str(p)] * t.num_rows, type=pa.string()))
        for t, p in zip(tables, files, strict=True)
    ]
    return pa.concat_tables(tagged, promote_options="permissive"), column


def _relation(table: Any) -> duckdb.DuckDBPyRelation:  # noqa: ANN401
    from bagel_mcp import query as q

    return q.from_arrow(table)


def _count(  # noqa: PLR0913
    request: Json,
    query: Json,
    entry: Json,
    files: list[Path],
    root: Path,
    since: datetime | None,
    until: datetime | None,
    complete: bool,
) -> Json:
    from bagel_mcp import query as q

    field = f'"{entry["time_field"]}"'
    bounds = []
    if since is not None:
        bounds.append(f"{field} >= {since.timestamp()!r}")
    if until is not None:
        bounds.append(f"{field} < {until.timestamp()!r}")
    # SQL text comes only from the administrator-owned local config (validated
    # identifiers, numeric bounds) and runs on bagel_mcp's sandboxed SELECT-only
    # connection; nothing in it comes from the cloud.
    match = " AND ".join([f"({entry['where']})", *bounds])
    span_sql = f"SELECT CAST(min({field}) AS DOUBLE), CAST(max({field}) AS DOUBLE) FROM data"  # noqa: S608
    count_sql = f"SELECT count(*) FROM data WHERE {match}"  # noqa: S608
    table, source_column = _table(files)
    span = q.sql(_relation(table), "data", span_sql).fetchone()
    count = q.sql(_relation(table), "data", count_sql).fetchone()[0]
    coverage = {
        "from": _iso(span[0]),
        "to": _iso(span[1]),
        "recordings": len(files),
        "complete": bool(
            complete and (until is None or (span[1] is not None and span[1] >= until.timestamp()))
        ),
    }
    windows = []
    limit = min(int(query.get("max_windows", 0)), MAX_WINDOWS)
    if query["aggregation"] == "windows" and limit:
        evidence = f', CAST("{entry["evidence"]}" AS VARCHAR)' if entry["evidence"] else ", ''"
        rows_sql = (
            f'SELECT {field}, "{source_column}"{evidence} FROM data '  # noqa: S608
            f"WHERE {match} AND {field} IS NOT NULL ORDER BY 1 LIMIT {limit}"
        )
        rows = q.sql(_relation(table), "data", rows_sql).fetchall()
        for ts, filename, ev in rows:
            source = Path(filename).resolve()
            windows.append(
                {
                    "t_start": float(ts),
                    "t_end": float(ts),
                    "source": str(source.relative_to(root))
                    if source.is_relative_to(root)
                    else source.name,
                    "evidence": (f"{entry['evidence']}={ev}" if entry["evidence"] else "")[:300],
                }
            )
    return _answer(request, "answered", count=int(count), windows=windows, coverage=coverage)


def valid_request(request: object) -> bool:
    """Shape check before evaluation; anything else is dropped (and logged)."""
    try:
        return (
            isinstance(request, dict)
            and request.get("schema") == SCHEMA
            and bool(QUERY_ID.fullmatch(request.get("query_id", "")))
            and isinstance(request.get("query"), dict)
            and _parse(request["deadline"]) is not None
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


class Channel(Protocol):
    """The delivery agent's authenticated mTLS control transport."""

    def request(
        self, method: str, route: str, body: Json | None = None, timeout: float = TRANSPORT_TIMEOUT
    ) -> Json:
        """Exchange one bounded control request."""


def local_deadline(request: Json, received: float) -> float:
    """Return a monotonic deadline from the gateway's own relative budget.

    The budget is deadline - issued_at, both gateway timestamps, so a robot whose
    wall clock is off still answers in time.
    """
    try:
        issued = _parse(request["issued_at"])
        budget = (_deadline(request) - issued).total_seconds() if issued else None
    except (KeyError, TypeError, ValueError):
        budget = None
    if budget is None:
        budget = (_deadline(request) - _now()).total_seconds()  # older requests: wall clock
    return received + max(0.0, min(budget, MAX_DEADLINE_SECONDS))


class QueryLoop:
    """Polls `GET /v1/control/queries` about once a second, independent of capture reconcile."""

    def __init__(self, channel: Channel, root: Path | str, sources: Path | str) -> None:
        """Bind the authenticated control channel and local delivery state."""
        self.channel, self.root, self.sources = channel, Path(root), Path(sources)
        self.stopping = threading.Event()
        self.answered: set[str] = set()
        self.deadlines: dict[str, float] = {}  # query_id -> monotonic deadline, from first sight
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="edge-answer")

    def poll_once(self) -> int:
        """Fetch, answer and post pending queries concurrently; returns how many were answered."""
        response = self.channel.request("GET", "queries")
        received = time.monotonic()
        queries = load_queries(self.sources)
        jobs = []
        for request in (response or {}).get("queries") or []:
            if not valid_request(request):
                log.warning("Dropping malformed edge query")
                continue
            qid = request["query_id"]
            deadline = self.deadlines.setdefault(qid, local_deadline(request, received))
            if qid in self.answered or deadline <= time.monotonic():
                continue
            jobs.append((qid, self.pool.submit(self._answer_one, request, queries, deadline)))
        done = 0
        for qid, job in jobs:  # each job ends by its own deadline, so none blocks the others
            if job.result():
                self.answered.add(qid)
                done += 1
        if len(self.answered) > MAX_REMEMBERED:
            self.answered.clear()
        now = time.monotonic()
        self.deadlines = {k: v for k, v in self.deadlines.items() if v > now - 60}
        return done

    def _answer_one(self, request: Json, queries: Json, deadline: float) -> bool:
        return self._post(fit(evaluate(request, self.root, queries)), deadline)

    def _post(self, body: Json, deadline: float) -> bool:
        """Post until accepted or refused, each attempt bounded by the time left."""
        import httpx

        while not self.stopping.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                self.channel.request(
                    "POST", "queries/answer", body, timeout=min(TRANSPORT_TIMEOUT, remaining)
                )
                return True
            except httpx.HTTPStatusError as exc:
                if (
                    exc.response.status_code < FIRST_SERVER_ERROR
                ):  # 409 final; 400/403 won't improve
                    log.warning("Edge answer refused: HTTP %s", exc.response.status_code)
                    return True
            except httpx.HTTPError:
                pass
            self.stopping.wait(min(0.5, max(0.0, deadline - time.monotonic())))
        return False

    def run(self) -> None:
        """Poll until stopped; failures back off and never end the loop."""
        while not self.stopping.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                log.warning("Edge query poll unavailable: %s", type(exc).__name__)
                self.stopping.wait(5)
                continue
            self.stopping.wait(POLL_SECONDS)
        self.pool.shutdown(wait=False, cancel_futures=True)
