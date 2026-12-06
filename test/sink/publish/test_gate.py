"""The fleet gate: one function every fleet entry point calls first.

It must never import paho at module import time (the rest of Bagel never pays
for MQTT), must honor the FLEET_ENABLED kill switch, and must turn a missing
optional dependency into a typed error with install guidance.
"""

import builtins
import importlib
import sys

import pytest

from bagel_mcp.settings import settings
from bagel_mcp.sink import publish


def test_disabled_wins_over_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FLEET_ENABLED", False)
    with pytest.raises(publish.FleetDisabledError, match="FLEET_ENABLED"):
        publish.require_fleet()


def test_missing_paho_raises_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "paho" or name.startswith("paho."):
            raise ImportError("No module named 'paho'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "paho", raising=False)
    monkeypatch.delitem(sys.modules, "paho.mqtt", raising=False)
    monkeypatch.delitem(sys.modules, "paho.mqtt.client", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(publish.FleetNotInstalledError, match="fleet"):
        publish.require_fleet()


def test_missing_cryptography_raises_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #326 review: a pip install with only the iot extra has paho but
    not cryptography, which identity, pairing and uploads need. The gate
    must close there, not only when paho is absent."""
    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "cryptography" or name.startswith("cryptography."):
            raise ImportError("No module named 'cryptography'")
        return real_import(name, *args, **kwargs)

    for mod in [m for m in sys.modules if m == "cryptography" or m.startswith("cryptography.")]:
        monkeypatch.delitem(sys.modules, mod)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(publish.FleetNotInstalledError, match="cryptography"):
        publish.require_fleet()


def test_fleet_status_reports_not_installed_without_cryptography(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bagel_mcp.sink.publish import control

    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, *args: object, **kwargs: object) -> object:
        if name == "cryptography":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    assert control._fleet_installed() is False


def test_gate_passes_when_installed_and_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("paho")
    monkeypatch.setattr(settings, "FLEET_ENABLED", True)
    assert publish.require_fleet() is None


def test_publish_package_does_not_import_paho_or_cryptography_eagerly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Importing bagel_mcp.sink.publish must not pull paho or cryptography in.

    Only require_fleet() imports paho; only identity.py's functions import
    cryptography (see identity.py's module docstring) -- so importing the
    package itself must stay light regardless of which submodule a caller
    reaches for next.
    """
    for name in [
        m
        for m in sys.modules
        if m == "paho"
        or m.startswith("paho.")
        or m == "cryptography"
        or m.startswith("cryptography.")
    ]:
        monkeypatch.delitem(sys.modules, name)
    # Import also overwrites sink.publish; restoring only sys.modules leaves
    # dotted lookups using a different package with none of its loaded children.
    import bagel_mcp.sink

    monkeypatch.delattr(bagel_mcp.sink, "publish")
    monkeypatch.delitem(sys.modules, "bagel_mcp.sink.publish", raising=False)
    importlib.import_module("bagel_mcp.sink.publish")
    assert not any(
        m == "paho" or m.startswith("paho.") or m == "cryptography" or m.startswith("cryptography.")
        for m in sys.modules
    )


def test_setting_default_is_enabled() -> None:
    assert settings.model_fields["FLEET_ENABLED"].default is True


def test_cold_import_check_restores_parent_and_loaded_child() -> None:
    import bagel_mcp.sink
    from bagel_mcp.sink.publish import capture_metadata

    original = bagel_mcp.sink.publish
    with pytest.MonkeyPatch.context() as isolated:
        test_publish_package_does_not_import_paho_or_cryptography_eagerly(isolated)
        assert bagel_mcp.sink.publish is not original
    assert bagel_mcp.sink.publish is original
    assert sys.modules["bagel_mcp.sink.publish"] is original
    assert bagel_mcp.sink.publish.capture_metadata is capture_metadata
    # Exercise the same dotted resolution used by downstream upload fixtures.
    with pytest.MonkeyPatch.context() as downstream:
        downstream.setattr("bagel_mcp.sink.publish.capture_metadata.load_identity", lambda _: None)
        assert capture_metadata.load_identity(None) is None
