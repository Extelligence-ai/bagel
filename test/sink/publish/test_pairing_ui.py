"""Exercise browser enrollment boundaries and the real durable client lifecycle."""

import json
import time
from pathlib import Path

import pytest
from filelock import FileLock
from starlette.testclient import TestClient

from bagel_mcp import mcp_compat
from bagel_mcp.settings import settings
from bagel_mcp.sink.publish import (
    FleetDisabledError,
    FleetNotInstalledError,
    identity,
    pairing,
    pairing_ui,
)
from test.sink.publish.test_pairing import CODE, response


def wait_for(predicate: object) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Worker did not finish")


@pytest.fixture
def ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple:
    monkeypatch.setattr(settings, "FLEET_PAIRING_UI_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(settings, "FLEET_ENROLL_URL", "https://fleet.example")
    server = mcp_compat.create_server("test", "127.0.0.1", 8000)
    manager = pairing_ui.register(server)
    app = server.sse_app()
    return TestClient(app, base_url="http://localhost:8000"), manager


def headers() -> dict:
    return {"Origin": "http://localhost:8000", "X-Bagel-CSRF": pairing_ui.CSRF}


def test_browser_cannot_enroll_cross_origin_or_use_arbitrary_service(ui: tuple) -> None:
    client, manager = ui
    body = {"code": CODE}
    page = client.get("/fleet/connect")
    assert page.status_code == 200
    assert pairing_ui.CSRF in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert client.get("/fleet/connect", headers={"Host": "attacker.example"}).status_code == 403
    assert client.post("/fleet/connect/start", json=body).status_code == 403
    assert (
        client.post(
            "/fleet/connect/start",
            json=body,
            headers={**headers(), "Origin": "https://attacker.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/fleet/connect/start", json=body, headers={**headers(), "X-Bagel-CSRF": "wrong"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/fleet/connect/start",
            json={**body, "url": "https://attacker.example"},
            headers=headers(),
        ).status_code
        == 409
    )
    assert not (manager.directory / "pairing-pending.json").exists()
    assert (
        client.post(
            "/fleet/connect/start",
            content="x" * 5000,
            headers={**headers(), "Content-Type": "application/json"},
        ).status_code
        == 413
    )


def test_browser_uses_real_key_then_installs_and_reloads_without_terminal(
    ui: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, manager = ui
    seen = []

    def exchange(pending: dict) -> dict:
        seen.append(pending)
        return {"status": "issued", **response(pending)}

    async def activate() -> bool:
        return True

    monkeypatch.setattr(pairing, "exchange", exchange)
    monkeypatch.setattr(pairing, "activate", activate)
    result = client.post(
        "/fleet/connect/start",
        json={"code": CODE},
        headers=headers(),
    )
    assert result.status_code == 200
    wait_for(lambda: manager.status()["status"] == "connected")
    public = client.get("/fleet/connect/status")
    assert CODE not in public.text
    assert "PRIVATE KEY" not in public.text
    assert public.json()["streams_reloaded"] is True
    assert identity.is_enrolled(manager.directory)
    assert len(seen) == 1
    assert (
        client.post(
            "/fleet/connect/start",
            json={"code": CODE},
            headers=headers(),
        ).status_code
        == 409
    )


def test_disabled_ui_registers_no_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FLEET_PAIRING_UI_ENABLED", False)
    server = mcp_compat.create_server("test", "127.0.0.1", 8000)
    assert pairing_ui.register(server) is None
    assert TestClient(server.sse_app()).get("/fleet/connect").status_code == 404


def test_restart_resumes_pending_key_without_a_browser_click(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    monkeypatch.setattr(settings, "FLEET_PAIRING_UI_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(settings, "FLEET_ENROLL_URL", "https://fleet.example")
    seen = []

    def exchange(request: dict) -> dict:
        seen.append(request)
        raise ValueError("denied with a SECRET in its body")

    monkeypatch.setattr(pairing, "exchange", exchange)
    manager = pairing_ui.register(mcp_compat.create_server("test", "127.0.0.1", 8000))
    wait_for(lambda: manager.status()["status"] == "error")
    assert seen == [pending]
    assert "SECRET" not in str(manager.status())
    assert pairing.prepare(tmp_path, "https://fleet.example", CODE) == pending


OTHER_ID = "pair_" + "c" * 32


def _resume(client: TestClient, body: dict) -> object:
    return client.post("/fleet/connect/start", json=body, headers=headers())


def _no_exchange(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def exchange(request: dict) -> dict:
        calls.append(request)
        raise ValueError("stop the worker after recording the request")

    monkeypatch.setattr(pairing, "exchange", exchange)
    return calls


@pytest.mark.parametrize(
    ("pairing_id", "message"),
    [
        (OTHER_ID, pairing.PAIRING_ID_MISMATCH.format(pairing_id=OTHER_ID)),
        ("pair_SHOUTING", pairing.PAIRING_ID_INVALID),
        (42, pairing.PAIRING_ID_INVALID),
    ],
)
def test_resume_refuses_another_assets_attempt(
    ui: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pairing_id: object, message: str
) -> None:
    client, manager = ui
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    calls = _no_exchange(monkeypatch)
    refused = _resume(client, {"resume": True, "pairing_id": pairing_id})
    assert refused.status_code == 409
    assert refused.json() == {"error": message}
    assert calls == []
    assert manager.worker is None
    assert not (tmp_path / "identity.yaml").exists()
    assert not (tmp_path / "robot.key").exists()
    assert pairing.load_pending(tmp_path) == pending
    # The lock was released: the right ID can still resume.
    assert _resume(client, {"resume": True, "pairing_id": CODE.split(".")[0]}).status_code == 200
    wait_for(lambda: manager.status()["status"] == "error")
    assert calls == [pending]


def test_resume_with_pairing_id_and_nothing_saved(ui: tuple, tmp_path: Path) -> None:
    client, _ = ui
    pairing_id = CODE.split(".")[0]
    refused = _resume(client, {"resume": True, "pairing_id": pairing_id})
    assert refused.status_code == 409
    assert refused.json() == {"error": pairing.PAIRING_ID_NO_PENDING.format(pairing_id=pairing_id)}
    assert list(tmp_path.glob("pairing-*.json")) == []


@pytest.mark.parametrize("bound", [True, False])
def test_resume_matching_or_unbound_continues_the_saved_attempt(
    ui: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: bool
) -> None:
    client, manager = ui
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    calls = _no_exchange(monkeypatch)
    body = {"resume": True, "pairing_id": CODE.split(".")[0]} if bound else {"resume": True}
    started = _resume(client, body)
    assert started.status_code == 200, started.text
    assert started.json()["public_key_sha256"] == pending["public_key_sha256"]
    wait_for(lambda: manager.status()["status"] == "error")
    assert calls == [pending]


def test_resume_rejects_unknown_fields(ui: tuple, tmp_path: Path) -> None:
    client, _ = ui
    pairing.prepare(tmp_path, "https://fleet.example", CODE)
    assert _resume(client, {"code": CODE, "pairing_id": OTHER_ID}).status_code == 409
    assert _resume(client, {"resume": True, "url": "https://x"}).status_code == 409


@pytest.mark.parametrize(("setting", "value"), [("FLEET_ENABLED", False), ("missing_paho", True)])
def test_pending_attempt_with_fleet_unavailable_keeps_the_server_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, value: bool
) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    monkeypatch.setattr(settings, "FLEET_PAIRING_UI_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(settings, "FLEET_ENROLL_URL", "https://fleet.example")
    if setting == "FLEET_ENABLED":
        monkeypatch.setattr(settings, "FLEET_ENABLED", value)
        expected = FleetDisabledError
    else:
        expected = FleetNotInstalledError

        def missing() -> None:
            raise FleetNotInstalledError("Fleet support is not installed.")

        monkeypatch.setattr(pairing_ui, "require_fleet", missing)
    monkeypatch.setattr(pairing, "exchange", lambda _: pytest.fail("must not contact the fleet"))
    server = mcp_compat.create_server("test", "127.0.0.1", 8000)
    manager = pairing_ui.register(server)  # must not raise
    assert manager.worker is None
    assert pairing.load_pending(tmp_path) == pending
    client = TestClient(server.sse_app(), base_url="http://localhost:8000")
    for body in ({"resume": True}, {"code": CODE}):
        refused = client.post("/fleet/connect/start", json=body, headers=headers())
        assert refused.status_code == 409
        assert refused.json()["error"]
        with pytest.raises(expected):
            manager.start()
    assert pairing.load_pending(tmp_path) == pending
    assert not (tmp_path / "identity.yaml").exists()


@pytest.mark.parametrize("saved", ["{}", "[]", '"x"', '{"url": "https://fleet.example"}', "{"])
def test_malformed_pending_attempt_keeps_the_server_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: str
) -> None:
    (tmp_path / "pairing-pending.json").write_text(saved)
    # Fleet available, so startup and the POST really read the malformed file.
    monkeypatch.setattr(pairing_ui, "require_fleet", lambda: None)
    loads = []
    real_load = pairing.load_pending
    monkeypatch.setattr(pairing, "load_pending", lambda *a: loads.append(a) or real_load(*a))
    monkeypatch.setattr(settings, "FLEET_PAIRING_UI_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(settings, "FLEET_ENROLL_URL", "https://fleet.example")
    monkeypatch.setattr(pairing, "exchange", lambda _: pytest.fail("must not contact the fleet"))
    server = mcp_compat.create_server("test", "127.0.0.1", 8000)
    manager = pairing_ui.register(server)  # must not raise
    assert manager.worker is None
    client = TestClient(server.sse_app(), base_url="http://localhost:8000")
    refused = client.post("/fleet/connect/start", json={"resume": True}, headers=headers())
    assert refused.status_code == 409
    assert len(loads) == 2  # boot auto-resume and the explicit retry both read it
    # The pairing lock was released for the next attempt.
    FileLock(str(tmp_path / ".pairing.lock"), thread_local=False).acquire(timeout=0).lock.release()


@pytest.mark.parametrize(
    "body", [{"resume": False}, {"resume": "yes"}, {"resume": True, "pairing_id": None}]
)
def test_resume_must_be_true_and_pairing_id_a_string(ui: tuple, tmp_path: Path, body: dict) -> None:
    client, manager = ui
    pairing.prepare(tmp_path, "https://fleet.example", CODE)
    assert _resume(client, body).status_code == 409
    assert manager.worker is None


def test_status_names_the_attempt_and_fleet_supplied_labels(
    ui: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, manager = ui
    pairing.prepare(tmp_path, "https://fleet.example", CODE)
    answers = iter(
        [
            {
                "status": "awaiting_confirmation",
                "workspace_name": "Acme",
                "asset_name": "r7",
                "token": "SECRET",
                "public_key_sha256": "x",
            },
        ]
    )

    def exchange(_: dict) -> dict:
        try:
            return next(answers)
        except StopIteration:
            raise ValueError("done") from None

    monkeypatch.setattr(pairing, "exchange", exchange)
    monkeypatch.setattr(pairing_ui.time, "sleep", lambda _: None)
    assert _resume(client, {"resume": True, "pairing_id": CODE.split(".")[0]}).status_code == 200
    wait_for(lambda: manager.status()["status"] == "error")
    public = client.get("/fleet/connect/status").json()
    assert public["pairing_id"] == CODE.split(".")[0]
    assert public["workspace_name"] == "Acme"
    assert public["asset_name"] == "r7"
    assert "SECRET" not in json.dumps(public)
