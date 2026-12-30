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
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol


class QueryIdentityChangedError(Exception):
    """Discard an answer whose pinned enrollment is no longer current."""


if TYPE_CHECKING:
    import duckdb

    from bagel_mcp.sink.publish.delivery.main import QueryChannel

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
EVAL_MEMORY_LIMIT = "512MB"  # per evaluation; DuckDB spills or fails rather than growing
POST_MARGIN_SECONDS = 1.0  # evaluation stops this long before the deadline to post
INTERRUPT_GRACE_SECONDS = 0.5  # keep re-interrupting a timed-out evaluation this long
INTERRUPT_REPEAT_SECONDS = 0.02  # pause between those interrupts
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


def evaluate(  # noqa: PLR0911, PLR0913 -- explicit pinned owner and honest answer statuses
    request: Json,
    root: Path | str,
    queries: Json,
    cancel: threading.Event | None = None,
    identity: Path | None = None,
    owner: Json | None = None,
) -> Json:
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
        if _COLUMNS_CALL.search(entry["where"]):
            return _answer(
                request,
                "error",
                errors=["where must name its columns directly; COLUMNS() is not supported"],
            )
        since, until = _parse(window.get("since")), _parse(window.get("until"))
        from bagel_mcp.artifacts import is_run_records_path

        root = Path(root).resolve()
        owned, unattributed = owned_by_current_enrolment(
            sorted(
                p
                for p in root.glob(entry["files"])
                if p.is_file()
                and p.resolve().is_relative_to(root)
                # Run records are never recordings; skip them before the ownership
                # check so unstamped records cannot mark answers incomplete.
                and not is_run_records_path(p, root)
            ),
            cancel,
            identity,
            owner,
        )
        _check(cancel)
        if not owned:
            return _answer(request, "no_data")
        files = list(owned)
        complete = len(files) <= MAX_FILES and not unattributed
        files = files[-MAX_FILES:]
        if len({p.suffix == ".parquet" for p in files}) > 1:
            return _answer(
                request,
                "error",
                errors=["files matches both Parquet and CSV recordings; use one format per query"],
            )
        body = _count(request, query, entry, files, root, since, until, complete, cancel)
        # DuckDB reopens files by path: a file replaced after the ownership check
        # could have been read without a valid stamp, so never post such an answer.
        if not _unchanged(owned, files):
            return _answer(
                request, "error", errors=["recordings changed during evaluation; ask again"]
            )
        return body
    except Cancelled:
        return _answer(request, "error", errors=["evaluation timed out"])
    except Exception as exc:
        log.warning("Edge query evaluation failed: %s", type(exc).__name__)
        return _answer(request, "error", errors=[f"evaluation failed: {type(exc).__name__}"])


def _version(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns]


def _stamped_owner(path: Path) -> tuple[object, list[int] | None]:
    """Return (owner, version) when the record matches this exact file version.

    The capture record binds an owner to the file's (dev, inode, mtime, ctime);
    any rewrite changes the ctime, so a stale stamp never matches and yields
    (None, None). The SHA-256 in the record is not recomputed here: hashing
    every recording on every query would not fit a query's deadline.
    """
    from bagel_mcp.sink.publish import capture_metadata

    try:
        record = json.loads(capture_metadata.metadata_path(path).read_text())
        version = _version(path)
        if record.get("file_version") != version:
            return None, None
        return record.get("owner"), version
    except (OSError, ValueError, AttributeError):
        return None, None


def _owner(identity: Path | None) -> Json | None:
    """Return the installation that authenticates queries, else the settings' one."""
    from bagel_mcp.sink.publish import FleetNotEnrolledError, capture_metadata
    from bagel_mcp.sink.publish import identity as fleet_identity

    if identity is None:
        return capture_metadata.current_owner()
    try:
        enrolled = fleet_identity.load_identity(Path(identity).parent)
    except (OSError, ValueError, FleetNotEnrolledError):
        return None
    installation = getattr(enrolled, "installation_id", None)
    if not installation:
        return None
    return {
        "tenant_id": enrolled.tenant,
        "robot_id": enrolled.robot_id,
        "installation_id": installation,
    }


def _foreign(owner: object) -> bool:
    return isinstance(owner, dict) and all(
        owner.get(k) for k in ("tenant_id", "robot_id", "installation_id")
    )


def owned_by_current_enrolment(
    files: list[Path],
    cancel: threading.Event | None = None,
    identity: Path | None = None,
    owner: Json | None = None,
) -> tuple[dict[Path, list[int]], bool]:
    """Keep only recordings stamped for the current enrolment.

    After a re-enrolment the previous tenant's recordings stay on disk (they are
    quarantined, never uploaded); answering from them would leak that tenant's
    data to the new one. Returns {path: version} of the owned files and whether
    any file was skipped without a valid stamp for some other installation
    (unstamped, rewritten, unreadable). Those may be this enrolment's own
    recordings, so the answer cannot claim complete coverage. Files validly
    stamped for another installation are skipped silently. Nothing is answered
    while the robot has no known installation.
    """
    current = owner if owner is not None else _owner(identity)
    if current is None:
        return {}, False
    owned, unattributed = {}, False
    for path in files:
        _check(cancel)
        owner, version = _stamped_owner(path)
        if owner == current and version is not None:
            owned[path] = version
        elif version is None or not _foreign(owner):
            unattributed = True
    return owned, unattributed


def _unchanged(owned: dict[Path, list[int]], files: list[Path]) -> bool:
    try:
        return all(_version(p) == owned[p] for p in files)
    except OSError:
        return False


_GLOB_CHARS = re.compile(r"([\[\]*?])")
# Only columns named in `where` are projected, so a COLUMNS() selector would see
# a narrowed set (or miss the column entirely): refuse it instead of answering wrong.
_COLUMNS_CALL = re.compile(r"\bcolumns\s*\(", re.IGNORECASE)
_IDENT_TOKEN = re.compile(r'"((?:[^"]|"")+)"|([A-Za-z_][A-Za-z0-9_]*)')


def _literal_path(path: Path) -> str:
    """Escape glob metacharacters so DuckDB reads exactly this file (`[ab].parquet`)."""
    return _GLOB_CHARS.sub(r"[\1]", str(path))


def needed_columns(columns: list[str], entry: Json) -> list[str]:
    """Return the data columns a query can touch.

    These are the time field, the evidence column and every column the `where`
    clause names. Anything else is never read, whatever its size or type.
    """
    tokens = set()
    for quoted, bare in _IDENT_TOKEN.findall(entry["where"]):
        tokens.add((quoted.replace('""', '"') if quoted else bare).lower())
    wanted = {
        entry["time_field"].lower(),
        *([entry["evidence"].lower()] if entry["evidence"] else []),
    }
    return [c for c in columns if c.lower() in wanted or c.lower() in tokens]


def _sql_list(paths: list[str]) -> str:
    """Return a SQL list literal of quoted strings (single quotes doubled)."""
    return "[" + ", ".join("'" + p.replace("'", "''") + "'" for p in paths) + "]"


class Scan:
    """A lazy, streaming DuckDB scan of an explicit, resolved file list.

    Files are an inline SQL list of glob-escaped literal paths (never re-globbed),
    read with union_by_name so per-file schema drift in unused columns is harmless.
    The list is inlined rather than bound as a parameter: a parameterised query is
    executed (and its whole result materialised) as soon as the relation is built,
    while this relation stays lazy and streams batch by batch into the sandbox.
    Only the needed columns are projected, and each row carries its file in a
    column name no data column uses. The SQL is built once per evaluation; each
    statement gets its own lazy relation over it, because a DuckDB relation's
    result can be streamed only once (1.3) and a lazy relation costs only a bind,
    never a scan or a materialisation.
    """

    def __init__(self, files: list[Path], entry: Json) -> None:
        """Resolve the projection once from the files' combined schema."""
        self._alias_dir: Path | None = None
        try:
            self._prepare(files, entry)
        except BaseException:
            self.close()
            raise

    def _prepare(self, files: list[Path], entry: Json) -> None:
        from bagel_mcp import query as q

        listing = _sql_list([_literal_path(self._readable(p, i)) for i, p in enumerate(files)])
        reader = "read_parquet" if all(p.suffix == ".parquet" for p in files) else "read_csv"
        connection = q.connection()
        columns = list(
            connection.sql(f"SELECT * FROM {reader}({listing}, union_by_name=true) LIMIT 0").columns  # noqa: S608
        )
        self.source_column = SOURCE_COLUMN
        while self.source_column in columns:
            self.source_column += "_"
        self.columns = needed_columns(columns, entry)
        self.time_column = next(
            (c for c in columns if c.lower() == entry["time_field"].lower()), entry["time_field"]
        )
        # Columns the count needs: the time field and the columns `where` names.
        self.filter_columns = needed_columns(columns, {**entry, "evidence": None})
        self.sql = (
            f"SELECT * FROM {reader}({listing}, union_by_name=true, "  # noqa: S608
            f"filename='{self.source_column}')"
        )

    def _readable(self, path: Path, index: int) -> Path:
        """Return a path DuckDB can open literally.

        DuckDB's glob treats a backslash as a separator/escape, and no escaping
        makes a name with a backslash and a glob character readable. Such a file is read through
        a safe-named symlink in a private temporary directory; window sources
        still resolve to the real file.
        """
        if "\\" not in str(path):
            return path
        if self._alias_dir is None:
            self._alias_dir = Path(tempfile.mkdtemp(prefix="bagel-edge-query-"))
        alias = self._alias_dir / f"f{index}{path.suffix}"
        alias.symlink_to(path)
        return alias

    def close(self) -> None:
        """Remove the private alias directory, if one was needed."""
        if self._alias_dir is not None:
            shutil.rmtree(self._alias_dir, ignore_errors=True)
            self._alias_dir = None

    def relation(
        self, columns: list[str] | None = None, *, source: bool = False
    ) -> duckdb.DuckDBPyRelation:
        """Return a fresh lazy relation of just `columns` (plus the file tag if asked).

        Nothing runs until the relation is streamed; each statement streams only
        what it needs (the per-row file tag only for windows).
        """
        from bagel_mcp import query as q

        wanted = list(self.columns if columns is None else columns)
        if source:
            wanted.append(self.source_column)
        projected = ", ".join('"' + c.replace('"', '""') + '"' for c in wanted) or "1 AS _"
        return q.connection().sql(f"SELECT {projected} FROM ({self.sql})")  # noqa: S608


class Cancelled(Exception):  # noqa: N818 -- a control signal, not an error report
    """The evaluation's time budget ran out."""


def _check(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled


def _count(  # noqa: PLR0913
    request: Json,
    query: Json,
    entry: Json,
    files: list[Path],
    root: Path,
    since: datetime | None,
    until: datetime | None,
    complete: bool,
    cancel: threading.Event | None = None,
) -> Json:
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
    scan = Scan(files, entry)
    try:
        return _count_scan(
            request,
            query,
            entry,
            files,
            root,
            since,
            until,
            complete,
            cancel,
            scan,
            field,
            match,
            span_sql,
            count_sql,
        )
    finally:
        scan.close()


def _count_scan(  # noqa: PLR0913
    request: Json,
    query: Json,
    entry: Json,
    files: list[Path],
    root: Path,
    since: datetime | None,
    until: datetime | None,
    complete: bool,
    cancel: threading.Event | None,
    scan: Scan,
    field: str,
    match: str,
    span_sql: str,
    count_sql: str,
) -> Json:
    from bagel_mcp import query as q

    source_column = scan.source_column
    # Hold each source relation until its result is fetched: a garbage-collected
    # relation silently truncates the stream feeding the sandbox (wrong counts).
    # The cancel flag is checked right before each statement starts.
    source = scan.relation([scan.time_column])
    _check(cancel)
    span = q.sql(source, "data", span_sql).fetchone()
    source = scan.relation(scan.filter_columns)
    _check(cancel)
    count = q.sql(source, "data", count_sql).fetchone()[0]
    coverage = {
        "from": _iso(span[0]),
        "to": _iso(span[1]),
        "recordings": len(files),
        # Complete only when recordings span the whole window: a window that starts
        # before the first recording (or ends after the last) is not fully covered.
        "complete": bool(
            complete
            and (since is None or (span[0] is not None and span[0] <= since.timestamp()))
            and (until is None or (span[1] is not None and span[1] >= until.timestamp()))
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
        source = scan.relation(source=True)
        _check(cancel)
        rows = q.sql(source, "data", rows_sql).fetchall()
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

    def snapshot(self) -> QueryChannel:
        """Pin enrollment and TLS for one query poll batch."""

    def request(
        self, method: str, route: str, body: Json | None = None, timeout: float = TRANSPORT_TIMEOUT
    ) -> Json:
        """Exchange one bounded control request."""


def evaluate_bounded(  # noqa: PLR0913 -- preserve public identity path plus explicit query owner
    request: Json,
    root: Path | str,
    queries: Json,
    budget: float,
    identity: Path | None = None,
    owner: Json | None = None,
) -> Json:
    """Run `evaluate` with a time budget.

    Past the budget the evaluation is cancelled and the answer is `error:
    evaluation timed out`, so one slow query never holds up the batch. A cancel
    flag stops it between statements, and its DuckDB connections are interrupted
    repeatedly for a short grace period: an interrupt sent while no statement is
    running is otherwise lost, and the next statement would run to completion.
    """
    if budget <= 0:
        return _answer(request, "error", errors=["evaluation timed out"])
    holder: dict[str, Any] = {}
    cancel = threading.Event()

    def run() -> None:
        from bagel_mcp import query as q

        # This thread's own connections: interrupting them stops only this query.
        holder["connections"] = (q.connection(), q.sandbox())
        try:  # bound the scan's memory on the robot (the sandbox's config is locked)
            q.connection().execute(f"SET memory_limit = '{EVAL_MEMORY_LIMIT}'")
        except Exception as exc:
            log.warning("Edge query memory limit not applied: %s", type(exc).__name__)
        holder["body"] = evaluate(request, root, queries, cancel, identity, owner)

    worker = threading.Thread(target=run, name="edge-evaluate", daemon=True)
    worker.start()
    worker.join(budget)
    if worker.is_alive():
        cancel.set()
        stop = time.monotonic() + INTERRUPT_GRACE_SECONDS
        while worker.is_alive() and time.monotonic() < stop:
            for connection in holder.get("connections", ()):
                connection.interrupt()
            worker.join(INTERRUPT_REPEAT_SECONDS)
        log.warning("Edge query evaluation timed out after %.1f s", budget)
        return _answer(request, "error", errors=["evaluation timed out"])
    return holder.get("body") or _answer(request, "error", errors=["evaluation failed"])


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
        # Scope answers to the installation whose identity authenticates this channel.
        identity = getattr(channel, "identity", None)
        self.identity = Path(identity) if identity is not None else None
        self.stopping = threading.Event()
        self.answered: set[tuple] = set()
        self.deadlines: dict[tuple, float] = {}  # query_id -> monotonic deadline, from first sight
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="edge-answer")

    def poll_once(self) -> int:
        """Fetch, answer and post pending queries concurrently; returns how many were answered."""
        channel = self.channel.snapshot()
        owner = dict(channel.owner)
        scope = tuple(owner[k] for k in ("tenant_id", "robot_id", "installation_id"))
        response = channel.request("GET", "queries")
        received = time.monotonic()
        queries = load_queries(self.sources)
        jobs = []
        for request in (response or {}).get("queries") or []:
            if not valid_request(request):
                log.warning("Dropping malformed edge query")
                continue
            qid = (scope, request["query_id"])
            deadline = self.deadlines.setdefault(qid, local_deadline(request, received))
            if qid in self.answered or deadline <= time.monotonic():
                continue
            jobs.append(
                (
                    qid,
                    self.pool.submit(self._answer_one, request, queries, deadline, channel, owner),
                )
            )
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

    def _answer_one(
        self, request: Json, queries: Json, deadline: float, channel: QueryChannel, owner: Json
    ) -> bool:
        remaining = deadline - time.monotonic()
        budget = remaining - min(POST_MARGIN_SECONDS, remaining / 4)  # leave time to post
        body = evaluate_bounded(request, self.root, queries, budget, self.identity, owner)
        return self._post(fit(body), deadline, channel)

    def _post(self, body: Json, deadline: float, channel: QueryChannel) -> bool:
        """Post until accepted or refused, each attempt bounded by the time left."""
        import httpx

        while not self.stopping.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                channel.request(
                    "POST", "queries/answer", body, timeout=min(TRANSPORT_TIMEOUT, remaining)
                )
                return True
            except QueryIdentityChangedError:
                return False
            except httpx.HTTPStatusError as exc:
                if (
                    exc.response.status_code < FIRST_SERVER_ERROR
                ):  # 409 final; 400/403 won't improve
                    log.warning("Edge answer refused: HTTP %s", exc.response.status_code)
                    return True
            except (httpx.HTTPError, TimeoutError):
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
