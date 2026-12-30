"""Exercise browser enrollment boundaries and the real durable client lifecycle."""

import json
import sys
import threading
import time
from collections.abc import Iterator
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

OTHER_ID = "pair_" + "c" * 32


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


def _cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(pairing, "require_fleet", lambda: None)
    monkeypatch.setattr(sys, "argv", ["pairing", *argv])
    return pairing.main()


@pytest.fixture
def resumed_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple]:
    """Restart with a saved attempt: the browser worker auto-resumes it and holds the lock."""
    entered, release = threading.Event(), threading.Event()

    def exchange(_: dict) -> dict:
        entered.set()
        release.wait(5)
        raise ValueError("fixture stopped")

    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    monkeypatch.setattr(settings, "FLEET_PAIRING_UI_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(settings, "FLEET_ENROLL_URL", "https://fleet.example")
    monkeypatch.setattr(pairing_ui, "require_fleet", lambda: None)
    monkeypatch.setattr(pairing, "exchange", exchange)
    manager = pairing_ui.register(mcp_compat.create_server("test", "127.0.0.1", 8000))
    assert entered.wait(2)
    yield manager, pending, release
    release.set()
    manager.worker.join(3)


def test_cli_resume_of_the_attempt_the_server_is_running_reports_in_progress(
    resumed_worker: tuple,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, pending, _ = resumed_worker
    pairing_id = CODE.split(".")[0]
    for argv in (["--resume", "--pairing-id", pairing_id], ["--resume"]):
        assert _cli(monkeypatch, argv) == pairing.EXIT_IN_PROGRESS == 0
        out = capsys.readouterr().out
        assert "already in progress" in out
        assert pending["public_key_sha256"] in out
        assert f"/fleet/connect#pairing_id={pairing_id}" in out
        assert "could not finish" not in out
    assert manager.worker.is_alive()
    assert pairing.load_pending(tmp_path) == pending
    assert manager.status()["pairing_id"] == pairing_id


def test_cli_resume_with_a_wrong_id_while_the_server_runs_refuses_and_changes_nothing(
    resumed_worker: tuple,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manager, pending, _ = resumed_worker
    wanted = OTHER_ID
    assert _cli(monkeypatch, ["--resume", "--pairing-id", wanted]) == 1
    assert pairing.PAIRING_ID_MISMATCH.format(pairing_id=wanted) in capsys.readouterr().out
    assert manager.worker.is_alive()
    assert pairing.load_pending(tmp_path) == pending
    assert pairing.active_attempt(tmp_path)["pairing_id"] == CODE.split(".")[0]


def test_worker_clears_its_marker_when_it_releases_the_lock(
    resumed_worker: tuple, tmp_path: Path
) -> None:
    manager, _, release = resumed_worker
    assert pairing.active_attempt(tmp_path)["pairing_id"] == CODE.split(".")[0]
    release.set()
    manager.worker.join(3)
    assert manager.status()["status"] == "error"
    assert pairing.active_attempt(tmp_path) is None
    FileLock(str(tmp_path / ".pairing.lock"), thread_local=False).acquire(timeout=0).lock.release()


@pytest.mark.parametrize("marker", [None, "other_key", "other_id"])
def test_cli_lock_busy_without_a_matching_attempt_is_a_clear_busy_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    marker: str | None,
) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    if marker == "other_key":
        pairing.mark_active(tmp_path, {**pending, "public_key_sha256": "f" * 64})
    elif marker == "other_id":
        pairing.mark_active(
            tmp_path, {**pending, "request": {**pending["request"], "pairing_id": OTHER_ID}}
        )
    monkeypatch.setattr(pairing, "exchange", lambda _: pytest.fail("must not contact the fleet"))
    holder = FileLock(str(tmp_path / ".pairing.lock"), thread_local=False)
    with holder.acquire(timeout=0):  # a lock holder that is not this attempt
        assert _cli(monkeypatch, ["--resume", "--pairing-id", CODE.split(".")[0]]) == 1
        out = capsys.readouterr().out
        assert "Another pairing is in progress" in out
        assert "already in progress" not in out
        assert _cli(monkeypatch, ["--url", "https://fleet.example", "--code", CODE]) == 1
        assert "Another pairing is in progress" in capsys.readouterr().out
    assert pairing.load_pending(tmp_path) == pending
    assert not identity.is_enrolled(tmp_path)


def test_cli_clears_a_stale_marker_once_it_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    pairing.mark_active(tmp_path, pending)  # left by a holder that died
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(pairing, "exchange", lambda p: response(p) | {"status": "issued"})

    async def activate() -> bool:
        return False

    monkeypatch.setattr(pairing, "activate", activate)
    assert _cli(monkeypatch, ["--resume"]) == 0
    assert identity.is_enrolled(tmp_path)
    assert pairing.active_attempt(tmp_path) is None


def _lock_is_free(directory: Path) -> bool:
    FileLock(str(directory / ".pairing.lock"), thread_local=False).acquire(timeout=0).lock.release()
    return True


def test_browser_start_clears_a_stale_marker_as_soon_as_it_holds_the_lock(
    ui: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manager = ui
    stale = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    pairing.mark_active(tmp_path, stale)  # a holder of attempt A died
    seen = []
    real_prepare = pairing.prepare

    def prepare(*args: object) -> dict:
        seen.append(pairing.active_attempt(tmp_path))
        return real_prepare(*args)

    monkeypatch.setattr(pairing_ui, "require_fleet", lambda: None)
    monkeypatch.setattr(pairing, "prepare", prepare)
    monkeypatch.setattr(pairing, "exchange", lambda _: {"status": "awaiting_confirmation"})
    other = "pair_" + "e" * 32 + "." + "f" * 64
    manager.start("https://fleet.example", other, None)
    assert seen == [None]  # no window where A's marker describes B's holder
    assert pairing.active_attempt(tmp_path)["pairing_id"] == other.split(".")[0]


def test_unreadable_pending_clears_a_stale_marker_and_frees_the_lock(
    ui: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manager = ui
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    pairing.mark_active(tmp_path, pending)
    (tmp_path / "pairing-pending.json").write_text("{}")
    monkeypatch.setattr(pairing_ui, "require_fleet", lambda: None)
    with pytest.raises(ValueError, match="unreadable"):
        manager.start()
    assert pairing.active_attempt(tmp_path) is None
    assert _lock_is_free(tmp_path)


def test_marker_unlink_failure_still_releases_the_lock(
    ui: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manager = ui
    pairing.prepare(tmp_path, "https://fleet.example", CODE)

    def broken(_: Path) -> None:
        raise PermissionError("marker")

    monkeypatch.setattr(pairing_ui, "require_fleet", lambda: None)
    monkeypatch.setattr(pairing, "clear_active", broken)
    with pytest.raises(PermissionError):
        manager.start()
    assert manager.worker is None
    assert _lock_is_free(tmp_path)


def test_cli_unwritable_lock_is_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))

    def denied(*_: object, **__: object) -> None:
        raise PermissionError("read-only volume")

    monkeypatch.setattr(FileLock, "acquire", denied)
    assert _cli(monkeypatch, ["--resume"]) == 1
    assert "pairing lock" in capsys.readouterr().out


@pytest.mark.parametrize("saved", ["[]", '"x"', "{"])
def test_cli_lock_busy_with_a_wrong_shape_pending_is_the_busy_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], saved: str
) -> None:
    (tmp_path / "pairing-pending.json").write_text(saved)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    with FileLock(str(tmp_path / ".pairing.lock"), thread_local=False).acquire(timeout=0):
        assert _cli(monkeypatch, ["--resume", "--pairing-id", CODE.split(".")[0]]) == 1
    assert "Another pairing is in progress" in capsys.readouterr().out


def test_cli_follow_up_link_uses_the_port_the_server_serves(
    resumed_worker: tuple, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pairing_id = CODE.split(".")[0]
    monkeypatch.setattr(settings, "MCP_SERVER_PORT", 8000)
    pairing_ui.set_port(8123)  # server.main() after parsing --port 8123
    assert _cli(monkeypatch, ["--resume"]) == 0
    assert f"http://localhost:8123/fleet/connect#pairing_id={pairing_id}" in capsys.readouterr().out


def test_cli_follow_up_without_a_known_port_names_the_page_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pending = pairing.prepare(tmp_path, "https://fleet.example", CODE)
    pairing.mark_active(tmp_path, pending)  # no port recorded
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    with FileLock(str(tmp_path / ".pairing.lock"), thread_local=False).acquire(timeout=0):
        assert _cli(monkeypatch, ["--resume"]) == 0
    out = capsys.readouterr().out
    assert "/fleet/connect#pairing_id=" in out
    assert "localhost:" not in out


def test_start_while_another_method_holds_the_lock_says_so(ui: tuple, tmp_path: Path) -> None:
    client, _manager = ui
    holder = FileLock(str(tmp_path / ".pairing.lock"), thread_local=False)
    with holder.acquire(timeout=0):  # e.g. a device-pairing step or the CLI
        reply = client.post("/fleet/connect/start", json={"code": CODE}, headers=headers())
    assert reply.status_code == 409
    assert reply.json() == {"error": pairing_ui.PAIRING_BUSY_MESSAGE}
    assert not (tmp_path / "pairing-pending.json").exists()
