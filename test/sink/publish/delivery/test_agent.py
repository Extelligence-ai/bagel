from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from bagel_mcp.sink.publish.delivery import contract
from bagel_mcp.sink.publish.delivery.main import Agent, SupersededError
from bagel_mcp.sink.publish.delivery.runtime import RuntimeFailureError

SPEC = dict(
    schema=contract.SCHEMA,
    name="capture",
    source="sensors",
    topics=["temperature"],
    trigger=dict(kind="periodic", topic="temperature", every_seconds=5),
    lookback_seconds=10,
    output_format="csv",
)


class Channel:
    def __init__(self) -> None:
        now = datetime.now(timezone.utc)
        self.identity = dict(
            tenant_id="t1",
            robot_id="r1",
            asset_id="a1",
            installation_id="i1",
            credential_generation=1,
        )
        self.job = dict(
            **self.identity,
            target_id="target1",
            revision=1,
            last_sequence=0,
            spec=SPEC,
            digest=contract.digest(SPEC),
            runtime=contract.RUNTIME,
            expires_at=(now + timedelta(hours=1)).isoformat(),
        )
        self.reports = []
        self.fail_status = None
        self.code = 500
        self.polls = 0
        self.supersede = False

    def current_identity(self) -> tuple[str, str]:
        return "t1", "r1"

    def request(self, method: str, route: str, body: dict | None = None) -> dict:
        if method == "GET":
            self.polls += 1
            if self.supersede and self.polls > 1:
                return dict(identity=self.identity, job=None)
            return dict(
                identity=self.identity,
                job=deepcopy(self.job),
                server_time=datetime.now(timezone.utc).isoformat(),
            )
        if route == "inventory":
            self.inventory = deepcopy(body)
            return {"accepted": True}
        if body["status"] == self.fail_status:
            raise httpx.HTTPStatusError(
                "lost response",
                request=httpx.Request("POST", "https://control/report"),
                response=httpx.Response(self.code),
            )
        self.reports.append(deepcopy(body))
        self.job["last_sequence"] = body["sequence"]
        return {"accepted": True}


class Runtime:
    digest = None

    def __init__(self) -> None:
        self.execution = {}
        self.calls = []
        self.fail = False
        self.prepared_stopped = False

    def inventory(self) -> dict:
        return {
            "protocol": 2,
            "runtime": contract.RUNTIME,
            "sources": {"sensors": ["temperature"]},
            "current_digest": self.digest,
        }

    def prepare(self, job: dict) -> Runtime:
        self.calls.append("prepare")
        if self.fail:
            raise RuntimeFailureError("unavailable topic")
        return self

    def activate(self, prepared: object) -> None:
        self.calls.append("activate")
        self.digest = contract.digest(SPEC)

    def restore(self, job: dict) -> None:
        self.calls.append("restore")
        self.digest = job["digest"]

    def discard_prepared(self) -> None:
        self.stop()

    def stop(self) -> None:
        self.prepared_stopped = True


def test_ack_only_after_activation_retry_lost_ack_and_restart(tmp_path: Path) -> None:
    channel, runtime = Channel(), Runtime()
    channel.fail_status = "active"
    agent = Agent(tmp_path, channel, runtime)
    with pytest.raises(httpx.HTTPStatusError):
        agent.tick()
    assert runtime.calls == ["prepare", "activate"]
    assert agent.state["active"]["digest"] == runtime.digest
    assert agent.state["pending_report"]["status"] == "active"
    channel.fail_status = None
    agent.tick()
    assert runtime.calls == ["prepare", "activate"]
    assert channel.reports[-1]["status"] == "active"
    restarted = Runtime()
    Agent(tmp_path, channel, restarted).restore()
    assert restarted.digest == runtime.digest and restarted.calls == ["restore"]


@pytest.mark.parametrize(
    "case",
    [
        "bad_digest",
        "expired",
        "foreign_generation",
        "superseded",
        "preparation_failure",
        "report_conflict",
        "offline",
    ],
)
def test_invalid_or_unconfirmed_delivery_never_activates(tmp_path: Path, case: str) -> None:
    channel, runtime = Channel(), Runtime()
    runtime.digest = "previous"
    if case == "bad_digest":
        channel.job["digest"] = "bad"
    if case == "expired":
        channel.job["expires_at"] = "2000-01-01T00:00:00+00:00"
    if case == "foreign_generation":
        channel.job["credential_generation"] = 99
    if case == "superseded":
        channel.supersede = True
    if case == "preparation_failure":
        runtime.fail = True
    if case in ("report_conflict", "offline"):
        channel.fail_status = "applying"
        channel.code = 409 if case == "report_conflict" else 503
    agent = Agent(tmp_path, channel, runtime)
    if case in ("foreign_generation", "report_conflict", "offline"):
        with pytest.raises((RuntimeFailureError, SupersededError, httpx.HTTPStatusError)):
            agent.tick()
    else:
        agent.tick()
    assert "activate" not in runtime.calls
    assert runtime.digest == "previous"
    assert not any(r["status"] == "active" for r in channel.reports)
    if case in ("report_conflict", "offline", "superseded"):
        assert runtime.prepared_stopped
    if case == "preparation_failure":
        agent.tick()
        assert runtime.calls == ["prepare"]  # no endless retry of known bad release


def test_interrupted_pending_activation_restores_only_prior_durable_active(tmp_path: Path) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    prior = {**channel.job, "target_id": "prior", "revision": 1}
    agent.state.update(active=prior, desired={**channel.job, "target_id": "pending", "revision": 2})
    agent.save()
    restarted = Agent(tmp_path, channel, runtime)
    restarted.restore()
    assert runtime.calls == ["restore"] and runtime.digest == prior["digest"]
    # Changing controller identity must not restore the prior controller's journal.
    channel.current_identity = lambda: ("t1", "replacement")
    runtime.calls.clear()
    restarted.restore()
    assert runtime.calls == []


def test_failed_activation_restores_previous_worker_and_cleans_failed_restore(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime

    class Worker:
        def __init__(self, name: str, fail: bool = False) -> None:
            self.job, self.fail, self.stopped = {"digest": name}, fail, False
            self.quota = 512 * 1024 * 1024

        def stop(self) -> None:
            self.stopped = True

        def discard_prepared(self) -> None:
            self.stop()

        def activate(self) -> None:
            if self.fail:
                raise RuntimeFailureError("activation interrupted")

    old, broken, restored = Worker("old"), Worker("new", True), Worker("old")
    (tmp_path / "sources.json").write_text("{}")
    runtime = BagelRuntime(tmp_path, tmp_path / "sources.json")
    runtime.worker = old
    monkeypatch.setattr(runtime, "prepare", lambda job: restored)
    with pytest.raises(RuntimeFailureError):
        runtime.activate(broken)
    assert old.stopped and broken.stopped and runtime.worker is restored
    failed_restore = Worker("old", True)
    monkeypatch.setattr(runtime, "prepare", lambda job: failed_restore)
    with pytest.raises(RuntimeFailureError):
        runtime.activate(Worker("new", True))
    assert failed_restore.stopped and runtime.worker is None


def test_gateway_denial_is_durable_across_restart(tmp_path: Path) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    agent.tick()
    agent.deny()
    recovered = Runtime()
    restarted = Agent(tmp_path, channel, recovered)
    restarted.restore()
    assert recovered.calls == []
    assert restarted.state["credential_denied"]


def test_stop_admission_and_restart_never_resurrect_capture(tmp_path: Path) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    agent.tick()
    channel.job.update(target_id="stop1", revision=2, operation="stop")
    channel.fail_status, channel.code = "applying", 409
    with pytest.raises(SupersededError):
        agent.tick()
    assert not runtime.prepared_stopped
    channel.fail_status = None
    agent.tick()
    assert runtime.prepared_stopped
    assert channel.reports[-1]["status"] == "stopped"
    restarted = Runtime()
    Agent(tmp_path, channel, restarted).restore()
    assert restarted.calls == []


def test_same_digest_new_revision_needs_admission(tmp_path: Path) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    agent.tick()
    channel.job.update(target_id="new", revision=2)
    channel.fail_status, channel.code = "applying", 409
    with pytest.raises(SupersededError):
        agent.tick()
    assert agent.state["active"]["target_id"] == "target1"


def test_inventory_contains_only_allowlisted_source_metadata(tmp_path: Path) -> None:
    import json

    from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime

    sources = tmp_path / "sources.json"
    sources.write_text(
        json.dumps(
            {
                "sources": {
                    "sensors": {
                        "sink": "mqtt",
                        "host": "secret",
                        "port": 1883,
                        "topics": ["temperature"],
                        "args": {"password": "secret"},
                    },
                    "unsupported": {"sink": "other"},
                }
            }
        )
    )
    result = BagelRuntime(tmp_path, sources).inventory()
    assert result == {
        "protocol": 2,
        "runtime": contract.RUNTIME,
        "sources": {"sensors": ["temperature"]},
        "current_digest": None,
    }


def test_control_channel_explicitly_advertises_stop_capable_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bagel_mcp.sink.publish.delivery.main import Channel as HttpChannel

    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("X-Capture-Protocol"))
        return httpx.Response(200, json={"job": None})

    original = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(handle))
    )
    channel = HttpChannel("unused")
    monkeypatch.setattr(channel, "config", lambda: ({}, "https://control", None))
    channel.request("GET", "next")
    assert seen == ["2"]


@pytest.mark.parametrize("status", [403, 503])
def test_inventory_outage_does_not_block_stop_but_denial_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    agent.tick()
    channel.job.update(target_id="stop", revision=2, operation="stop")
    original = channel.request

    def request(method: str, route: str, body: dict | None = None) -> dict:
        if route == "inventory":
            raise httpx.HTTPStatusError(
                "inventory unavailable",
                request=httpx.Request("POST", "https://control/inventory"),
                response=httpx.Response(status),
            )
        return original(method, route, body)

    monkeypatch.setattr(channel, "request", request)
    if status == 403:
        with pytest.raises(httpx.HTTPStatusError):
            agent.tick()
        assert not runtime.prepared_stopped
    else:
        agent.tick()
        assert runtime.prepared_stopped
        assert channel.reports[-1]["status"] == "stopped"


def test_broken_source_config_reports_no_capabilities_without_blocking_stop(tmp_path: Path) -> None:
    from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime

    sources = tmp_path / "sources.json"
    sources.write_text("{invalid")
    runtime = BagelRuntime(tmp_path, sources)
    assert runtime.inventory()["sources"] == {}
    sources.unlink()
    assert runtime.inventory()["sources"] == {}


def test_confirmed_stop_heartbeats_do_not_return_to_applying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    agent.tick()
    channel.job.update(target_id="stop", revision=2, operation="stop")
    monkeypatch.setattr(runtime, "stop", lambda: setattr(runtime, "digest", None))
    agent.tick()
    count = len(channel.reports)
    agent.tick()
    Agent(tmp_path, channel, Runtime()).tick()
    assert [r["status"] for r in channel.reports[count:]] == ["stopped", "stopped"]


def test_restore_authenticates_installation_before_any_capture_effect(tmp_path: Path) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    agent.tick()
    channel.identity["installation_id"] = "replacement"
    restarted_runtime = Runtime()
    Agent(tmp_path, channel, restarted_runtime).restore()
    assert not restarted_runtime.calls


def test_identical_redeploy_restarts_worker_with_new_provenance(tmp_path: Path) -> None:
    channel, runtime = Channel(), Runtime()
    agent = Agent(tmp_path, channel, runtime)
    agent.tick()
    channel.job.update(target_id="new-target", revision=2)
    seen = []
    prepare = runtime.prepare

    def record(job: dict) -> Runtime:
        seen.append(job["target_id"])
        return prepare(job)

    runtime.prepare = record
    agent.tick()
    assert seen == ["new-target"]
    assert agent.state["active"]["target_id"] == "new-target"
    assert runtime.calls == ["prepare", "activate", "prepare", "activate"]


def test_wire_timestamp_accepts_z_and_rejects_naive_time() -> None:
    from bagel_mcp.sink.publish.delivery.main import timestamp

    assert timestamp("2026-12-05T00:00:00Z") == timestamp("2026-12-05T00:00:00+00:00")
    with pytest.raises(ValueError, match="timezone"):
        timestamp("2026-12-05T00:00:00")


def test_worker_storage_isolated_for_identical_spec_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import json
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery import runtime

    process = Mock(stdout=io.StringIO(""), stdin=io.StringIO())
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: process)
    job = Channel().job
    first = runtime.Worker(job, tmp_path, tmp_path / "sources.json")
    second = runtime.Worker({**job, "target_id": "second"}, tmp_path, tmp_path / "sources.json")
    assert first.root != second.root
    assert json.loads((first.root / "job.json").read_text())["target_id"] == "target1"
    assert json.loads((second.root / "job.json").read_text())["target_id"] == "second"


def test_storage_quota_includes_buffers_and_receipts(tmp_path: Path) -> None:
    from bagel_mcp.sink.publish.delivery.worker import artifact_bytes

    for relative, content in [
        ("old/cache/buffer", b"x" * 100),
        ("old/uploads/receipt", b"y" * 100),
        ("old/artifacts/pipeline/clip", b"abc"),
        ("new/artifacts/clip", b"defg"),
    ]:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    assert artifact_bytes(tmp_path) == 207


def test_restore_failure_still_polls_authoritative_stop(tmp_path: Path) -> None:
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery.main import reconcile_once

    agent = Mock()
    agent.restore.side_effect = RuntimeError("prior source unavailable")
    reconcile_once(agent, Runtime())
    agent.tick.assert_called_once()


def test_stopped_worker_reclaims_only_own_cache_once(tmp_path: Path) -> None:
    import json
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery.runtime import Worker

    worker = object.__new__(Worker)
    worker.root, worker.job, worker._cache_cleaned = tmp_path, Channel().job, False
    worker.process = Mock()
    worker.process.poll.return_value = 0
    (tmp_path / "job.json").write_text(json.dumps(worker.job))
    for name in ("cache", "artifacts", "uploads"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "keep").write_bytes(b"data")
    worker.stop()
    assert not (tmp_path / "cache").exists()
    assert (tmp_path / "artifacts/keep").read_bytes() == b"data"
    assert (tmp_path / "uploads/keep").read_bytes() == b"data"
    (tmp_path / "cache").mkdir()  # A later recovery may use the same target again.
    (tmp_path / "cache/new").write_bytes(b"new worker")
    worker.stop()
    assert (tmp_path / "cache/new").exists()


def test_recovery_roots_and_orphan_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery import runtime

    def spawn(*args: object, **kwargs: object) -> Mock:
        process = Mock(stdout=io.StringIO(""), stdin=io.StringIO())
        process.poll.return_value = 0
        return process

    monkeypatch.setattr(runtime.subprocess, "Popen", spawn)
    job = Channel().job
    first = runtime.Worker(job, tmp_path, tmp_path / "sources.json")
    second = runtime.Worker(job, tmp_path, tmp_path / "sources.json")
    assert first.root != second.root
    for worker in (first, second):
        (worker.root / "cache").mkdir()
        (worker.root / "cache/data").write_bytes(b"owned")
    supervisor = runtime.BagelRuntime(tmp_path, tmp_path / "sources.json")
    assert (second.root / "cache/data").exists()  # Locked, even if mocked process is dead.
    first.stop()
    assert (second.root / "cache/data").exists()
    second._lease.close()  # Simulate supervisor/child crash releasing the kernel lease.
    supervisor.reclaim_caches()
    assert not (second.root / "cache").exists()
    assert (second.root / "job.json").exists()


def test_storage_admission_accounts_for_both_buffer_segments() -> None:
    from bagel_mcp.sink.publish.delivery.worker import storage_limits

    with pytest.raises(ValueError, match="both live buffer"):
        storage_limits({"buffer_bytes_per_topic": 128 * 1024**2}, 8)
    with pytest.raises(ValueError, match="both live buffer"):
        storage_limits({"buffer_bytes_per_topic": 1024, "artifact_quota_bytes": 4096}, 2)
    assert storage_limits({"buffer_bytes_per_topic": 1024, "artifact_quota_bytes": 4097}, 2) == (
        1024,
        4097,
    )


def test_failed_prepare_does_not_leak_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery import runtime

    process = Mock(stdout=io.StringIO(""), stdin=io.StringIO())
    process.poll.return_value = 1
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: process)
    supervisor = runtime.BagelRuntime(tmp_path, tmp_path / "sources")
    for _ in range(3):
        with pytest.raises(RuntimeFailureError):
            supervisor.prepare(Channel().job)
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setattr(runtime.subprocess, "Popen", Mock(side_effect=OSError("spawn failed")))
    with pytest.raises(OSError, match="spawn failed"):
        supervisor.prepare(Channel().job)
    assert list(tmp_path.iterdir()) == []


def test_handoff_admission_excludes_only_predecessor_cache(tmp_path: Path) -> None:
    from bagel_mcp.sink.publish.delivery.worker import artifact_bytes, preparation_bytes

    for relative in ("old/cache/buffer", "old/artifacts/clip", "new/cache/buffer"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)
    assert artifact_bytes(tmp_path) == 300
    assert preparation_bytes(tmp_path, tmp_path / "old/cache") == 200
    with pytest.raises(ValueError, match="outside"):
        preparation_bytes(tmp_path, tmp_path.parent / "foreign/cache")


def test_failed_prepare_keeps_captured_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery import runtime

    process = Mock(stdout=io.StringIO(""), stdin=io.StringIO())
    process.poll.return_value = 1
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: process)
    worker = runtime.Worker(Channel().job, tmp_path, tmp_path / "sources")
    (worker.root / "artifacts").mkdir()
    clip = worker.root / "artifacts/clip"
    clip.write_bytes(b"preserve")
    worker.discard_prepared()
    assert clip.read_bytes() == b"preserve"
    clip.unlink()
    worker.discard_prepared()
    assert not worker.root.exists()


def test_preparation_counts_each_included_file_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink.publish.delivery.worker import preparation_bytes

    excluded = tmp_path / "old/cache/buffer"
    included = tmp_path / "old/artifacts/clip"
    for path in (excluded, included):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"clip")
    original = Path.stat
    counts = []

    def observe(path: Path, *args: object, **kwargs: object) -> object:
        assert path != excluded  # Excluded cache can grow/rotate without affecting this scan.
        if path == included:
            counts.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", observe)
    assert preparation_bytes(tmp_path, excluded.parent) == 4
    assert counts == [included]


def test_failed_cache_removal_blocks_replacement_and_preserves_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery import runtime

    process = Mock(stdout=io.StringIO(""), stdin=io.StringIO())
    process.poll.return_value = 0
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: process)
    sources = tmp_path / "sources.json"
    sources.write_text('{"artifact_quota_bytes":4096}')
    releases = tmp_path / "releases"
    supervisor = runtime.BagelRuntime(releases, sources)
    old = runtime.Worker(Channel().job, releases, sources)
    supervisor.worker = old
    cache = old.root / "cache/buffer"
    cache.parent.mkdir()
    cache.write_bytes(b"x" * 4096)
    clip = old.root / "artifacts/clip"
    clip.parent.mkdir()
    clip.write_bytes(b"retain capture")
    candidate = runtime.Worker(Channel().job, releases, sources)
    candidate.quota = 4096
    activate = Mock()
    monkeypatch.setattr(candidate, "activate", activate)
    monkeypatch.setattr(runtime.shutil, "rmtree", Mock(side_effect=OSError("removal denied")))
    monkeypatch.setattr(supervisor, "prepare", Mock(side_effect=RuntimeFailureError("over quota")))
    with pytest.raises(RuntimeFailureError, match="quota reached after predecessor stop"):
        supervisor.activate(candidate)
    activate.assert_not_called()
    assert supervisor.worker is None
    assert cache.stat().st_size == 4096
    assert clip.read_bytes() == b"retain capture"


def test_activation_quota_failure_reports_deployment_failed(tmp_path: Path) -> None:
    class QuotaRuntime(Runtime):
        def activate(self, prepared: object) -> None:
            raise RuntimeFailureError("Capture storage quota reached after predecessor stop.")

    channel, runtime = Channel(), QuotaRuntime()
    Agent(tmp_path, channel, runtime).tick()
    assert channel.reports[-1]["status"] == "failed"
    assert "quota" in str(channel.reports[-1])
    assert runtime.prepared_stopped


@pytest.mark.parametrize("retained,edited,allowed", [(1024, 8192, False), (4096, 512, True)])
def test_activation_uses_worker_ready_quota_despite_config_edit(
    tmp_path: Path, retained: int, edited: int, allowed: bool
) -> None:
    import json
    import queue
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery.runtime import BagelRuntime, Worker

    releases = tmp_path / "releases"
    releases.mkdir()
    (releases / "retained-clip").write_bytes(b"x" * 2048)
    sources = tmp_path / "sources.json"
    sources.write_text(json.dumps({"artifact_quota_bytes": edited}))
    prepared = object.__new__(Worker)
    prepared.job = Channel().job
    prepared.process = Mock()
    prepared.process.poll.return_value = None
    prepared.events = queue.Queue()
    prepared.events.put(
        {"type": "ready", "digest": prepared.job["digest"], "quota_bytes": retained}
    )
    prepared.wait("ready")
    assert prepared.quota == retained
    prepared.activate = Mock()
    prepared.discard_prepared = Mock()
    runtime = BagelRuntime(releases, sources)
    if allowed:
        runtime.activate(prepared)
        prepared.activate.assert_called_once()
    else:
        with pytest.raises(RuntimeFailureError, match="quota reached"):
            runtime.activate(prepared)
        prepared.activate.assert_not_called()
        prepared.discard_prepared.assert_called_once()


def test_repeated_discard_is_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import io
    from unittest.mock import Mock

    from bagel_mcp.sink.publish.delivery import runtime

    process = Mock(stdout=io.StringIO(""), stdin=io.StringIO())
    process.poll.return_value = 1
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **kw: process)
    worker = runtime.Worker(Channel().job, tmp_path, tmp_path / "sources")
    worker.discard_prepared()
    worker.discard_prepared()
    assert not worker.root.exists()
    assert "retained" not in caplog.text


def test_query_channel_never_reloads_new_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock

    from bagel_mcp.sink.publish import identity as identity_module
    from bagel_mcp.sink.publish.delivery.edge_query import QueryIdentityChangedError
    from bagel_mcp.sink.publish.delivery.main import Channel

    path = tmp_path / "identity.yaml"
    path.write_text(json.dumps({"tenant": "A", "robot_id": "r", "installation_id": "ia"}))
    for filename in ("ca.crt", "robot.crt", "robot.key"):
        (tmp_path / filename).write_bytes(b"fixture")
    monkeypatch.setattr(
        identity_module,
        "load_identity",
        lambda _: SimpleNamespace(tenant="A", robot_id="r", installation_id="ia"),
    )
    context_a = object()
    channel = Channel(path)
    config = Mock(return_value=({}, "https://control", context_a))
    monkeypatch.setattr(channel, "config", config)
    pinned = channel.snapshot()
    observed = []
    real_client = httpx.AsyncClient

    def client(**kwargs: object) -> httpx.AsyncClient:
        observed.append(kwargs["verify"])
        return real_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
        )

    monkeypatch.setattr(httpx, "AsyncClient", client)
    pinned.request("GET", "queries")
    path.write_text(json.dumps({"tenant": "B", "robot_id": "r", "installation_id": "ib"}))
    with pytest.raises(QueryIdentityChangedError):
        pinned.request("POST", "queries/answer", {})
    assert observed == [context_a]
    assert config.call_count == 1
    path.write_text("tenant: [unterminated")
    with pytest.raises(QueryIdentityChangedError):
        pinned.request("POST", "queries/answer", {})
    assert observed == [context_a]


def test_query_slow_https_total_deadline_releases_enrollment_lock(tmp_path: Path) -> None:  # noqa: PLR0915 -- complete isolated HTTPS/lock fixture
    """A slow drip must not monopolize enrollment or extend the total budget."""
    import datetime
    import ipaddress
    import json
    import ssl
    import subprocess
    import sys
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from bagel_mcp.sink.publish.delivery.main import Channel

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    for filename in ("ca.crt", "robot.crt"):
        (tmp_path / filename).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "robot.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    entered = threading.Event()

    class Slow(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            entered.set()
            try:
                for _ in range(100):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.08)
            except (OSError, ssl.SSLError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "robot.crt", tmp_path / "robot.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # Alternate filename must supply BOTH ownership and TLS, not canonical yaml.
    path = tmp_path / "alternate.yaml"
    value = {
        "tenant": "a",
        "robot_id": "r",
        "installation_id": "i",
        "renew_url": f"https://127.0.0.1:{server.server_port}",
    }
    path.write_text(json.dumps(value))
    pinned = Channel(path).snapshot()
    # Renewal bookkeeping/format changes do not change owner/TLS fingerprint.
    path.write_text(json.dumps({**value, "last_renewal_attempt_at": "later"}, indent=2))
    errors = []

    def request() -> None:
        try:
            pinned.request("POST", "queries/answer", {}, timeout=0.7)
        except Exception as exc:
            errors.append(exc)

    start = time.monotonic()
    worker = threading.Thread(target=request)
    worker.start()
    try:
        assert entered.wait(2)
        process = subprocess.run(  # noqa: S603 -- fixed interpreter and test-only lock probe
            [
                sys.executable,
                "-c",
                "from bagel_mcp.sink.publish.identity import enrollment_lock; import sys; "
                "lock=enrollment_lock(sys.argv[1],timeout=.3); lock.acquire(); lock.release()",
                str(tmp_path),
            ],
            check=False,
            capture_output=True,
            timeout=2,
        )
        assert process.returncode == 0, process.stderr
        worker.join(2)
        assert not worker.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], TimeoutError)
        assert time.monotonic() - start < 2
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)


def test_upload_refusals_ride_on_the_next_report(tmp_path: Path) -> None:
    from bagel_mcp.sink.publish.delivery.main import record_upload_result

    channel, runtime = Channel(), Runtime()
    channel.fail_status = "active"
    agent = Agent(tmp_path, channel, runtime)
    record_upload_result(agent, {"refused": 3, "requeued": 0})
    with pytest.raises(httpx.HTTPStatusError):
        agent.tick()
    assert agent.state["pending_report"]["uploads"] == {"refused": 3, "requeued": 0}
