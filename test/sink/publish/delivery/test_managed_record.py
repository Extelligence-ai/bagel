"""Managed capture records: written after enqueue, never changing a capture's outcome."""

from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

from bagel_mcp.provenance import code_identity, keys, manifest, record
from bagel_mcp.provenance.counters import Counters, records_dir
from bagel_mcp.provenance.managed import ManagedRecorder, records_limit
from bagel_mcp.sink.publish import uploads
from bagel_mcp.sink.publish.delivery import worker

TARGET = "tgt_" + "0123456789abcdef" * 2
EVENT = uuid.UUID("fedcba9876543210fedcba9876543210")
SPEC = {
    "name": "pick",
    "lookback_seconds": 5,
    "trigger": {"kind": "periodic", "topic": "/t", "every_seconds": 5},
}
CODE = code_identity.CodeIdentity(
    identity={"bagel_version": "2.5.2", "vcs_ref": "a" * 40, "dirty": False, "libs": None},
    detail={"libs": {"pyarrow": "18"}},
)


class Pipeline:
    """Writes one CSV per capture into the release, like write_topics_to_file."""

    def __init__(self, directory: Path) -> None:
        self.directory, self._produced, self.n = directory, [], 0

    def run_at(self, asof: float, capture_owner: dict | None = None) -> None:
        out = self.directory / "artifacts" / "pipeline=pick" / f"{asof}.{self.n}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"t,v\n{asof},{self.n}\n")
        self.n += 1
        self._produced.append(out)


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    directory = tmp_path / "releases" / "rev1"
    directory.mkdir(parents=True)
    enqueue = Mock()
    monkeypatch.setattr(uploads, "enqueue", enqueue)
    monkeypatch.setattr(uuid, "uuid4", lambda: EVENT)
    return {"directory": directory, "enqueue": enqueue, "pipeline": Pipeline(directory)}


def job(target: str = TARGET) -> dict:
    return {
        "target_id": target,
        "digest": "e" * 64,
        "tenant_id": "org",
        "robot_id": "robot",
        "installation_id": "install",
    }


def recorder(directory: Path, quota: int = 10**9, sublimit: int = 10**8) -> ManagedRecorder:
    return ManagedRecorder(
        directory,
        quota=quota,
        sublimit=sublimit,
        code=CODE,
        used_bytes=lambda: worker.artifact_bytes(directory.parent),
    )


def capture(
    release: dict, rec: ManagedRecorder | None, target: str = TARGET, quota: int = 10**9
) -> dict:
    p = release["pipeline"]
    return worker.capture_once(
        1700000000.0,
        pipeline=p,
        original=p.run_at,
        directory=release["directory"],
        job=job(target),
        spec=SPEC,
        source={},
        quota=quota,
        recorder=rec,
    )


def test_a_completed_capture_writes_exactly_one_fleet_record(release: dict) -> None:
    event = capture(release, recorder(release["directory"]))
    assert event["status"] == "completed" and event["run_record"] == "written"
    assert event["event_id"] == EVENT.hex
    runs = records_dir(release["directory"])
    assert len(list(runs.glob("*.json"))) == 1 and not list(runs.glob("*.tmp"))
    key = keys.fleet(TARGET, EVENT.hex)
    run = record.read(runs, key)
    assert run.identity.fleet.pipeline_revision == "e" * 64 and run.reproducible
    base, outputs = record.read_outputs(runs, run, run.attempts[0])
    assert base == "release"
    assert [o.path for o in outputs] == [a["path"] for a in event["artifacts"]]
    assert event["run_records_omitted"] == dict.fromkeys(event["run_records_omitted"], 0)


def _comparable(event: dict) -> dict:
    return {
        k: v
        for k, v in event.items()
        if k not in ("run_record", "run_record_code")
        and k not in ("run_records_omitted", "uploads_refused", "upload_request_bytes")
    }


def test_an_invalid_key_changes_nothing_but_the_record_fields(
    release: dict, tmp_path: Path
) -> None:
    baseline = capture(release, None, target="target1")  # provenance disabled
    baseline_enqueues = [(*c.args[2:], c.kwargs) for c in release["enqueue"].call_args_list]
    release["enqueue"].reset_mock()
    release["pipeline"].n = 0
    event = capture(release, recorder(release["directory"]), target="target1")
    enqueues = [(*c.args[2:], c.kwargs) for c in release["enqueue"].call_args_list]
    assert enqueues == baseline_enqueues  # same provenance, owner and stamping mode
    assert _comparable(event) == _comparable(baseline)
    assert (event["run_record"], event["run_record_code"]) == ("omitted", "invalid_key")
    assert event["run_records_omitted"]["invalid_key"] == 1
    assert not list(records_dir(release["directory"]).glob("*.json"))


def test_a_record_writer_failure_keeps_the_capture_completed(
    release: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(record, "write", Mock(side_effect=RuntimeError("disk on fire")))
    event = capture(release, recorder(release["directory"]))
    provenance = release["enqueue"].call_args.args[2]
    assert event["status"] == "completed" and event["event_id"] == provenance["bagel_event_id"]
    assert (event["run_record"], event["run_record_code"]) == ("omitted", "record_error")
    assert event["run_records_omitted"]["record_error"] == 1
    assert release["enqueue"].call_count == 1  # the upload receipt is unchanged


def test_the_sublimit_omits_records_but_never_refuses_captures(release: dict) -> None:
    rec = recorder(release["directory"], sublimit=10)
    for _ in range(3):
        event = capture(release, rec)
        assert event["status"] == "completed"
        assert event["run_record_code"] == "quota_reached"
    assert event["run_records_omitted"]["quota_reached"] == 3


def test_an_oversize_manifest_is_omitted_and_counted(
    release: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manifest, "MAX_BYTES", 16)
    event = capture(release, recorder(release["directory"]))
    assert event["status"] == "completed" and event["run_record_code"] == "manifest_oversize"
    assert event["run_records_omitted"]["manifest_oversize"] == 1
    assert not list(records_dir(release["directory"]).glob("*.outputs.parquet"))


def test_counters_survive_a_restart_and_later_successful_captures(release: dict) -> None:
    capture(release, recorder(release["directory"]), target="target1")
    restarted = recorder(release["directory"])  # a new worker process
    assert restarted.snapshot()["run_records_omitted"]["invalid_key"] == 1
    later = capture(release, restarted)
    assert later["run_record"] == "written"
    assert later["run_records_omitted"]["invalid_key"] == 1


def test_capture_quota_refusal_reports_the_stable_code(release: dict) -> None:
    (release["directory"] / "buffer").write_bytes(b"x" * 10)
    event = capture(release, recorder(release["directory"]), quota=10)
    assert event["status"] == "failed" and event["error"] == "quota_reached"
    assert "run_record" not in event and "run_records_omitted" in event


def test_a_failure_after_allocation_reuses_the_event_id(release: dict) -> None:
    release["enqueue"].side_effect = OSError("receipt disk full")
    event = capture(release, recorder(release["directory"]))
    assert event["status"] == "failed" and event["event_id"] == EVENT.hex
    assert "run_record" not in event


def test_records_sublimit_defaults_to_five_percent_and_never_fails_preparation() -> None:
    assert records_limit({}, 512 * 1024 * 1024) == int(512 * 1024 * 1024 * 0.05)
    assert records_limit({"run_records_max_bytes": 1000}, 10_000) == 1000
    assert records_limit({"run_records_max_bytes": 10**9}, 10_000) == 500
    assert records_limit({"run_records_max_bytes": "lots"}, 10_000) == 500


def test_counters_are_excluded_from_scans_but_counted_in_quota(release: dict) -> None:
    from bagel_mcp.artifacts import is_run_records_path

    Counters(release["directory"]).omitted("quota_reached")
    path = records_dir(release["directory"]) / "counters.state"
    assert is_run_records_path(path, release["directory"].parent)
    assert worker.artifact_bytes(release["directory"].parent) >= path.stat().st_size


def test_an_unknown_code_identity_still_records_but_never_claims_reproducible(
    release: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_kwargs: object) -> None:
        raise RuntimeError("git exploded")

    monkeypatch.setattr(code_identity, "current", boom)
    rec = ManagedRecorder(
        release["directory"],
        quota=10**9,
        sublimit=10**8,
        code=code_identity.safe_current(lambda: {"build_id": "b"}),
        used_bytes=lambda: 0,
    )
    event = capture(release, rec)
    assert event["status"] == "completed" and event["run_record"] == "written"
    run = record.read(records_dir(release["directory"]), keys.fleet(TARGET, EVENT.hex))
    assert run.reproducible is False


def test_the_worker_guards_code_identity_at_preparation() -> None:
    source = Path(worker.__file__).read_text()
    assert "code_identity.safe_current(build_provenance)" in source
    assert "code_identity.current(" not in source


def test_a_full_sublimit_creates_no_files_per_omitted_capture(release: dict) -> None:
    rec = recorder(release["directory"], sublimit=0)
    for _ in range(3):
        assert capture(release, rec)["run_record_code"] == "quota_reached"
    names = {p.name for p in records_dir(release["directory"]).glob("*")}
    assert names <= {"counters.state", "counters.state.lock"}  # no per-key locks
