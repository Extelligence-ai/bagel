"""Delivery authorization, retry and durable recovery semantics."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from bagel_mcp.sink.publish.applications import contract
from bagel_mcp.sink.publish.applications.main import Agent
from bagel_mcp.sink.publish.applications.runtime import DockerRuntime
from test.sink.publish.applications.test_application_runtime import BINDING, PAIR, Engine


class Channel:
    def __init__(self) -> None:
        self.binding = dict(BINDING)
        self.jobs = []
        self.reports = []
        self.inventory = None
        self.deny = False
        self.reject_apply = False
        self.lose_report = False
        self.lose_status = None
        self.time = datetime.now(timezone.utc)

    def current_identity(self) -> tuple[str, str]:
        return "t1", "robot1"

    def request(self, method: str, route: str, body: dict | None = None) -> dict:
        if self.deny or (self.reject_apply and route == "report" and body["status"] == "applying"):
            status = 403 if self.deny else 409
            response = httpx.Response(
                status, request=httpx.Request(method, "https://fleet.example")
            )
            response.raise_for_status()
        if route == "next":
            return {
                "identity": {**self.binding, "robot_id": "robot1", "asset_id": "asset1"},
                "server_time": self.time.isoformat(),
                "jobs": self.jobs,
            }
        if route == "inventory":
            self.inventory = body["inventory"]
        if route == "report":
            self.reports.append(deepcopy(body))
            for job in self.jobs:
                if job["target_id"] == body["target_id"]:
                    job.update(status=body["status"], sequence=body["sequence"])
                    if body["status"] == "applying":
                        job["admitted_at"] = self.time.isoformat()
            if body["status"] == self.lose_status:
                self.lose_status = None
                raise httpx.ConnectError("lost admission acknowledgment")
            if self.lose_report:
                self.lose_report = False
                raise httpx.ConnectError("lost response")
        return {"accepted": True}


def provision(tmp_path: Path) -> tuple[Agent, Channel, Engine]:
    engine = Engine()
    channel = Channel()
    ready = tmp_path / "ready"
    ready.write_text("ready")
    config = {
        "applications": {
            "inspection": {
                "registry_prefixes": ["registry.example/"],
                "ready_file": str(ready),
                "health_timeout_seconds": 2,
            }
        }
    }
    agent = Agent(
        tmp_path / "agent", channel, config, lambda *args: DockerRuntime(*args, run=engine.run)
    )
    agent.tick()
    channel.jobs = [
        {
            "target_id": "target1",
            "status": "queued",
            "admission_authorized": True,
            "sequence": 0,
            "application": "inspection",
            "desired": PAIR,
            "desired_digest": contract.digest(PAIR),
            "previous": None,
            "expected_inventory": contract.digest(channel.inventory),
            "expires_at": (channel.time + timedelta(hours=1)).isoformat(),
            "spec": {"runtime": "docker-application-v1", "platforms": ["linux/arm64"]},
        }
    ]
    return agent, channel, engine


def test_success_reports_health_only_after_running_container(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.tick()
    assert [r["status"] for r in channel.reports] == ["verifying", "applying", "healthy"]
    assert channel.reports[-1]["observed_digest"] == contract.digest(PAIR)
    assert len([c for c in engine.commands if c[0] == "create"]) == 1
    agent.tick()
    assert len([c for c in engine.commands if c[0] == "create"]) == 1


def test_denied_or_superseded_authorization_never_activates(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.deny = True
    with pytest.raises(httpx.HTTPStatusError):
        agent.tick()
    assert not any(c[0] == "create" for c in engine.commands)
    channel.deny = False
    channel.reject_apply = True
    agent.tick()
    assert not any(c[0] == "create" for c in engine.commands)


def test_retry_keeps_report_sequence_and_body(tmp_path: Path) -> None:
    agent, channel, _ = provision(tmp_path)
    channel.lose_report = True
    agent.tick()
    first = deepcopy(channel.reports[-1])
    agent.tick()
    assert channel.reports[1] == first
    assert channel.reports[-1]["status"] == "healthy"


def test_expiry_and_changed_inventory_fail_before_application_effects(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.time += timedelta(hours=2)
    agent.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert not any(c[0] == "create" for c in engine.commands)


def test_interrupted_attempt_is_not_silently_reapplied(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    engine.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        agent.tick()
    restarted = Agent(
        agent.root, channel, agent.config, lambda *args: DockerRuntime(*args, run=engine.run)
    )
    restarted.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert not any(c["State"]["Running"] for c in engine.containers.values())
    assert len([c for c in engine.commands if c[0] == "create"]) == 1


def test_restart_recovers_previous_pair_only_after_network_authorization(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.tick()
    previous = deepcopy(PAIR)
    desired = deepcopy(PAIR)
    desired["software"]["version"] = "2"
    channel.jobs = [
        {
            **channel.jobs[0],
            "target_id": "target2",
            "status": "queued",
            "admitted_at": None,
            "sequence": 0,
            "desired": desired,
            "desired_digest": contract.digest(desired),
            "previous": previous,
            "expected_inventory": contract.digest(agent.runtimes["inspection"].inventory()),
        }
    ]
    engine.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        agent.tick()
    channel.deny = True
    restarted = Agent(
        agent.root, channel, agent.config, lambda *args: DockerRuntime(*args, run=engine.run)
    )
    before = deepcopy(engine.containers)
    assert not restarted.runtimes
    with pytest.raises(httpx.HTTPStatusError):
        restarted.tick()
    assert engine.containers == before
    channel.deny = False
    restarted.tick()
    assert restarted.runtimes["inspection"].current() == (previous, True)
    assert sum(c["State"]["Running"] for c in engine.containers.values()) == 1


def test_lost_admission_ack_restages_and_activates_once(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.lose_status = "applying"
    agent.tick()
    assert not any(c[0] == "create" for c in engine.commands)
    agent.tick()
    assert [r["status"] for r in channel.reports].count("verifying") == 1
    assert channel.reports[-1]["status"] == "healthy"
    assert sum(c[0] == "create" for c in engine.commands) == 1


def test_identical_running_release_still_requires_admission_without_restart(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.tick()
    channel.jobs = [
        {
            **channel.jobs[0],
            "target_id": "no-op",
            "status": "queued",
            "admitted_at": None,
            "sequence": 0,
            "previous": PAIR,
            "expected_inventory": contract.digest(agent.runtimes["inspection"].inventory()),
        }
    ]
    before = len(engine.commands)
    agent.tick()
    assert [r["status"] for r in channel.reports[-2:]] == ["applying", "healthy"]
    assert not any(c[0] in ("create", "start", "stop") for c in engine.commands[before:])


def test_missing_local_admission_journal_never_reapplies_server_admitted_target(
    tmp_path: Path,
) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.jobs[0].update(status="applying", admitted_at=channel.time.isoformat())
    agent.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert not any(c[0] == "create" for c in engine.commands)


def test_stopped_container_is_a_failed_attempt_not_active(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.tick()
    engine.run(["stop", agent.runtimes["inspection"].state["active"]["container"]])
    agent.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert channel.inventory["current"] is None


def test_explicit_recovery_replaces_an_unhealthy_matching_pair_once(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.tick()
    runtime = agent.runtimes["inspection"]
    engine.containers[runtime.state["active"]["container"]]["State"]["Health"]["Status"] = (
        "unhealthy"
    )
    channel.jobs = [
        {
            **channel.jobs[0],
            "target_id": "restore",
            "rollback_of": "original",
            "status": "queued",
            "sequence": 0,
            "admitted_at": None,
            "expected_inventory": contract.digest(runtime.inventory()),
        }
    ]
    agent.tick()
    assert channel.reports[-1]["status"] == "healthy"
    assert len([c for c in engine.commands if c[0] == "create"]) == 2
    engine.containers[runtime.state["active"]["container"]]["State"]["Health"]["Status"] = (
        "unhealthy"
    )
    agent.tick()
    assert channel.reports[-1]["status"] == "active"
    assert len([c for c in engine.commands if c[0] == "create"]) == 2


def test_generation_rotation_preserves_running_resources_and_reconciles(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.tick()
    before = deepcopy(engine.containers)
    channel.binding["credential_generation"] = 2
    restarted = Agent(agent.root, channel, agent.config, agent.runtime_factory)
    assert not restarted.runtimes
    restarted.tick()
    assert engine.containers == before
    assert channel.reports[-1]["status"] == "healthy"


def test_new_installation_cannot_recover_stale_application_before_authorization(
    tmp_path: Path,
) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.tick()
    channel.binding["installation_id"] = "replacement"
    before = list(engine.commands)
    restarted = Agent(agent.root, channel, agent.config, agent.runtime_factory)
    assert engine.commands == before
    with pytest.raises(ValueError, match="Installation changed"):
        restarted.tick()
    assert engine.commands == before


def test_one_unavailable_application_does_not_block_other_inventory(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    agent.config["applications"]["unavailable"] = agent.config["applications"]["inspection"]
    factory = agent.runtime_factory

    def isolated(root: Path, name: str, config: dict, binding: dict) -> DockerRuntime:
        if name == "unavailable":
            raise RuntimeError("daemon unavailable")
        return factory(root, name, config, binding)

    agent.runtime_factory = isolated
    agent.tick()
    assert channel.reports[-1]["status"] == "healthy"
    assert "unavailable" not in agent.runtimes
    assert any(c["State"]["Running"] for c in engine.containers.values())


def test_lost_admission_ack_does_not_send_second_applying_sequence(tmp_path: Path) -> None:
    agent, channel, _ = provision(tmp_path)
    channel.lose_status = "applying"
    agent.tick()
    admitted = [r for r in channel.reports if r["status"] == "applying"][-1]
    agent.tick()
    retries = [r for r in channel.reports if r["status"] == "applying"]
    assert retries == [admitted, admitted]  # Exact outbox replay, no new admission.
    assert channel.reports[-1]["status"] == "healthy"


@pytest.mark.parametrize("expires", ["2099-01-01", None, "invalid"])
def test_malformed_admission_time_cannot_activate(tmp_path: Path, expires: str | None) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.jobs[0]["expires_at"] = expires
    agent.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert not engine.containers


def test_inventory_outage_for_one_app_does_not_block_other_recovery(tmp_path: Path) -> None:
    agent, channel, _ = provision(tmp_path)
    channel.jobs = []
    agent.config["applications"]["second"] = agent.config["applications"]["inspection"]
    request = channel.request
    seen = []

    def outage(method: str, route: str, body: dict | None = None) -> dict:
        if route == "inventory":
            seen.append(body["application"])
            if body["application"] == "inspection":
                raise httpx.ConnectError("inventory unavailable")
        return request(method, route, body)

    channel.request = outage
    agent.tick()
    assert seen == ["inspection", "second"]
    assert set(agent.runtimes) == {"inspection", "second"}


@pytest.mark.parametrize("failure", ["http", "subprocess"])
def test_failed_staging_does_not_starve_later_jobs(tmp_path: Path, failure: str) -> None:
    import subprocess

    agent, channel, engine = provision(tmp_path)
    channel.jobs.append({**channel.jobs[0], "target_id": "second"})
    app = agent.runtimes["inspection"]
    original = app.prepare
    discarded = []
    cleanup = app.discard_staged

    def discard() -> None:
        discarded.append(True)
        cleanup()

    def prepare(pair: dict, target: str) -> dict:
        if target == "target1":
            if failure == "http":
                raise httpx.ConnectError("unavailable")
            raise subprocess.TimeoutExpired("docker", 1)
        return original(pair, target)

    app.discard_staged = discard
    app.prepare = prepare
    agent.tick()
    assert discarded
    assert channel.reports[-1]["target_id"] == "second"
    assert channel.reports[-1]["status"] == "healthy"
    assert len(engine.containers) == 1


def test_restart_after_persisted_applying_does_not_activate(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    attempt = {"sequence": 1, "admitted": True, "started": False}
    agent.state["attempts"]["target1"] = attempt
    agent.save()
    channel.jobs[0].update(status="applying", admitted_at=channel.time.isoformat())
    channel.time += timedelta(hours=2)
    agent.tick()
    assert not engine.containers
    assert channel.reports[-1]["status"] == "failed"


@pytest.mark.parametrize("route", ["inventory", "report"])
def test_rejected_post_staging_cleans_volume_and_continues(tmp_path: Path, route: str) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.jobs.append({**channel.jobs[0], "target_id": "second"})
    app = agent.runtimes["inspection"]
    prepare = app.prepare
    request = channel.request
    volume = app.prefix + "-model-owned"

    def staged(pair: dict, target: str) -> dict:
        result = prepare(pair, target)
        if target == "target1":
            engine.volumes[volume] = {"bagel.owner": contract.digest(BINDING)}
            app.state["staged"] = {"volume": volume, "seed": volume + "-seed"}
            app.save()
        return result

    def reject(method: str, path: str, body: dict | None = None) -> dict:
        if (
            path == route
            and app.state.get("staged")
            and (route == "inventory" or body.get("status") == "applying")
        ):
            httpx.Response(
                409, request=httpx.Request(method, "https://fleet.example")
            ).raise_for_status()
        return request(method, path, body)

    app.prepare = staged
    channel.request = reject
    agent.tick()
    assert volume not in engine.volumes
    assert "staged" not in app.state
    assert channel.reports[-1]["target_id"] == "second"
    assert channel.reports[-1]["status"] == "healthy"


@pytest.mark.parametrize("restart", [False, True])
def test_lost_ack_cannot_activate_after_expiry_or_restart(tmp_path: Path, restart: bool) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.lose_status = "applying"
    agent.tick()
    if restart:
        agent = Agent(agent.root, channel, agent.config, agent.runtime_factory)
    else:
        channel.jobs[0]["expires_at"] = "2000-01-01T00:00:00Z"
    agent.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert not any(c[0] == "create" for c in engine.commands)


def test_retry_expiry_during_restaging_never_activates(tmp_path: Path) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.lose_status = "applying"
    agent.tick()
    runtime = agent.runtimes["inspection"]
    prepare = runtime.prepare

    def expire_while_preparing(desired: dict, target: str) -> dict:
        prepared = prepare(desired, target)
        channel.time += timedelta(hours=2)
        return prepared

    runtime.prepare = expire_while_preparing
    agent.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert "during staging" in channel.reports[-1]["detail"]
    assert not any(c[0] == "create" for c in engine.commands)


@pytest.mark.parametrize("authorization", [False, None, "true", 1])
def test_retry_requires_explicit_provider_authorization(
    tmp_path: Path, authorization: object
) -> None:
    agent, channel, engine = provision(tmp_path)
    channel.lose_status = "applying"
    agent.tick()
    if authorization is None:
        channel.jobs[0].pop("admission_authorized", None)
    else:
        channel.jobs[0]["admission_authorized"] = authorization
    agent.tick()
    assert channel.reports[-1]["status"] == "failed"
    assert not any(c[0] == "create" for c in engine.commands)
