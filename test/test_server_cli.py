"""`bagel-mcp` flags: an MCP client that spawns the server needs `--transport stdio`."""

import logging
import pathlib

import pytest

from bagel_mcp import mcp_compat, server
from bagel_mcp.settings import settings


@pytest.fixture
def run_server(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> dict:
    received: dict = {}
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(tmp_path))

    def fake(instance: object, transport: str, host: str, port: int) -> None:
        received.update(instance=instance, transport=transport, host=host, port=port)

    monkeypatch.setattr(mcp_compat, "run_server", fake)
    return received


def test_defaults_come_from_settings(run_server: dict) -> None:
    server.main([])
    assert run_server == {
        "instance": server.server,
        "transport": settings.MCP_TRANSPORT,
        "host": settings.MCP_SERVER_HOST,
        "port": settings.MCP_SERVER_PORT,
    }


def test_flags_override_settings(run_server: dict) -> None:
    server.main(["--transport", "stdio", "--host", "0.0.0.0", "--port", "8100"])  # noqa: S104
    assert run_server["transport"] == "stdio"
    assert run_server["host"] == "0.0.0.0"  # noqa: S104
    assert run_server["port"] == 8100


def test_unknown_transport_is_rejected(run_server: dict) -> None:
    with pytest.raises(SystemExit):
        server.main(["--transport", "carrier-pigeon"])
    assert run_server == {}


def test_star_hint_shows_on_first_start_only(
    run_server: dict, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        server.main([])
        server.main([])
    assert [r.getMessage() for r in caplog.records].count(server.STAR_HINT) == 1


@pytest.mark.parametrize("action", ["maybe_enroll_on_first_boot", "start", "stop"])
def test_fleet_lifecycle_failure_does_not_stop_stdio(
    run_server: dict, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from bagel_mcp.sink.publish import identity
    from bagel_mcp.sink.publish.delivery import service

    def fail() -> None:
        raise RuntimeError("transient fleet failure")

    monkeypatch.setattr(
        identity if action == "maybe_enroll_on_first_boot" else service, action, fail
    )
    server.main(["--transport", "stdio"])
    assert run_server["transport"] == "stdio"


def test_missing_fleet_extra_keeps_stdio_available(
    run_server: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink import publish

    def unavailable() -> None:
        raise publish.FleetNotInstalledError("missing optional dependencies")

    monkeypatch.setattr(publish, "require_fleet", unavailable)
    server.main(["--transport", "stdio"])
    assert run_server["transport"] == "stdio"


def test_disabled_fleet_never_loads_optional_lifecycle(
    run_server: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink import publish

    monkeypatch.setattr(settings, "FLEET_ENABLED", False)
    monkeypatch.setattr(
        publish, "require_fleet", lambda: pytest.fail("fleet gate called while disabled")
    )
    server.main(["--transport", "stdio"])
    assert run_server["transport"] == "stdio"


def test_base_server_import_without_fleet_dependencies() -> None:
    import subprocess
    import sys

    result = subprocess.run(  # noqa: S603 -- fixed interpreter and inline import probe
        [
            sys.executable,
            "-c",
            """
import sys, importlib.abc
class MissingFleet(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('paho', 'cryptography'):
            raise ModuleNotFoundError(fullname)
sys.meta_path.insert(0, MissingFleet())
import bagel_mcp.server
assert 'bagel_mcp.sink.publish.delivery.service' not in sys.modules
import tempfile
from bagel_mcp.settings import settings
with tempfile.TemporaryDirectory() as root:
    settings.FLEET_IDENTITY_DIRECTORY = root
    settings.STARTUP_PIPELINES_FILE = None
    settings.FLEET_ENABLED = False
    status = bagel_mcp.server.describe_stream_status()
    assert status['enabled'] is False and status['enrolled'] is False
    assert bagel_mcp.server.unenroll_fleet_identity()['deleted'] == []
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "tool,action",
    [("describe_stream_status", "fleet_status"), ("unenroll_fleet_identity", "unenroll_identity")],
)
def test_local_fleet_tools_do_not_require_optional_dependencies(
    monkeypatch: pytest.MonkeyPatch, tool: str, action: str
) -> None:
    from bagel_mcp.sink import publish
    from bagel_mcp.sink.publish import control

    monkeypatch.setattr(publish, "require_fleet", lambda: pytest.fail("optional gate called"))
    monkeypatch.setattr(control, action, lambda: {"local": True})
    assert getattr(server, tool)() == {"local": True}
