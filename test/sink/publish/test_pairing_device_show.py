"""The read-only device-pairing show command: schema, exit codes, and that it only reads."""

import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from bagel_mcp.sink.publish import pairing_device as pd

URL = "https://fleet.example"
DEVICE_CODE = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
NOW = 1_800_000_000.0
REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def waiting(tmp_path: Path) -> dict:
    keyed = pd.new_attempt(tmp_path / "keygen", URL)
    body = {
        "pairing_id": "dpair_" + "2" * 32,
        "device_code": DEVICE_CODE,
        "user_code": "BCDF-GH23",
        "public_key_sha256": keyed["public_key_sha256"],
        "verification_uri": "https://fleet.example/robots",
        "expires_in": 600,
        "interval": 5,
    }
    clock = pd.Clock(wall=NOW, mono=10.0, boot_id=None, process="p")
    return pd.parse_start_response(keyed, body, clock)


def write(directory: Path, state: dict, shown: str | None = None, at: float = NOW) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    pd.write_status(directory, state, now=at, display_state=shown, pid=4242)


def test_no_status_file_is_the_none_shape_and_creates_nothing(tmp_path: Path) -> None:
    missing = tmp_path / "identity"
    shown, code = pd.show(missing, NOW)
    assert code == pd.EXIT_NONE == 3
    assert shown == {
        "state": "none",
        "user_code": None,
        "fingerprint_display": None,
        "public_key_sha256": None,
        "verification_uri": None,
        "expires_at": None,
        "updated_at": None,
        "stale": False,
    }
    assert not missing.exists()


def test_pending_shows_the_code_with_exit_0(tmp_path: Path, waiting: dict) -> None:
    write(tmp_path, waiting)
    shown, code = pd.show(tmp_path, NOW + 60)
    assert code == pd.EXIT_CODE_SHOWN == 0
    assert list(shown) == list(pd.SHOW_KEYS)
    assert shown["state"] == "pending"
    assert shown["user_code"] == "BCDF-GH23"
    assert shown["verification_uri"] == "https://fleet.example/robots"
    assert shown["expires_at"] == "2027-01-15T08:10:00Z"
    assert shown["updated_at"] == "2027-01-15T08:00:00Z"
    assert shown["stale"] is False
    assert shown["public_key_sha256"] == waiting["public_key_sha256"]
    assert shown["fingerprint_display"] == pd.format_fingerprint(waiting["public_key_sha256"])
    assert "request_id" not in shown
    assert "pid" not in shown


@pytest.mark.parametrize(
    ("display", "age", "code"),
    [
        ("pending", 181, 4),
        ("pending", 180, 0),
        ("enrolled", 0, 2),
        ("enrolled", 3600, 2),
        ("disabled", 0, 3),
        ("disabled", 3600, 3),
        ("denied", 0, 5),
        ("denied", 3600, 5),
        ("conflict", 0, 6),
        ("conflict", 3600, 6),
        ("keyed", 0, 7),
        ("backoff", 0, 7),
        ("installing", 0, 7),
        ("keyed", 181, 4),
        ("backoff", 181, 4),
    ],
)
def test_exit_codes(tmp_path: Path, waiting: dict, display: str, age: int, code: int) -> None:
    write(tmp_path, waiting, shown=display)
    shown, got = pd.show(tmp_path, NOW + age)
    assert got == code
    assert shown["state"] == display
    assert shown["stale"] is (age > pd.STALE_AFTER_S)


@pytest.mark.parametrize(
    "display", ["keyed", "backoff", "installing", "enrolled", "denied", "conflict", "disabled"]
)
def test_only_pending_carries_code_uri_and_expiry(
    tmp_path: Path, waiting: dict, display: str
) -> None:
    write(tmp_path, waiting, shown=display)
    shown, _ = pd.show(tmp_path, NOW)
    assert shown["user_code"] is shown["verification_uri"] is shown["expires_at"] is None
    assert shown["fingerprint_display"] is not None
    assert shown["public_key_sha256"] is not None
    assert shown["updated_at"] is not None


@pytest.mark.parametrize(
    "damage",
    [
        "not json",
        "[]",
        json.dumps({"state": "pending"}),
    ],
)
def test_invalid_status_file_is_the_none_shape_with_exit_1(tmp_path: Path, damage: str) -> None:
    (tmp_path / pd.STATUS_FILE).write_text(damage)
    shown, code = pd.show(tmp_path, NOW)
    assert code == pd.EXIT_ERROR == 1
    assert shown["state"] == "none"
    assert shown["stale"] is False


def test_tampered_status_file_never_leaks_an_injected_secret(tmp_path: Path, waiting: dict) -> None:
    write(tmp_path, waiting)
    status = json.loads((tmp_path / pd.STATUS_FILE).read_text())
    status["device_code"] = DEVICE_CODE
    (tmp_path / pd.STATUS_FILE).write_text(json.dumps(status))
    shown, code = pd.show(tmp_path, NOW)
    assert code == 1
    assert DEVICE_CODE not in json.dumps(shown)


def test_main_json_honours_the_identity_directory_setting(
    tmp_path: Path,
    waiting: dict,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = tmp_path / "identity"
    write(directory, waiting, at=__import__("time").time())
    monkeypatch.setenv("FLEET_IDENTITY_DIRECTORY", str(directory))
    assert pd.main(["--show", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["user_code"] == "BCDF-GH23"
    assert list(printed) == list(pd.SHOW_KEYS)


def test_main_text_shows_the_grouped_fingerprint_only(
    tmp_path: Path,
    waiting: dict,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(tmp_path, waiting, at=__import__("time").time())
    monkeypatch.setenv("FLEET_IDENTITY_DIRECTORY", str(tmp_path))
    assert pd.main(["--show"]) == 0
    out = capsys.readouterr().out
    assert "BCDF-GH23" in out
    assert pd.format_fingerprint(waiting["public_key_sha256"]) in out
    assert waiting["public_key_sha256"] not in out


def test_show_is_read_only(
    tmp_path: Path,
    waiting: dict,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = tmp_path / "identity"
    write(directory, waiting, at=__import__("time").time())
    secret = directory / pd.STATE_FILE
    pd.save_state(directory, waiting)
    secret.chmod(0)  # reading the secret state file would fail
    (directory / pd.STATUS_FILE).chmod(0o400)
    directory.chmod(0o500)  # creating anything (a lock, a temp file) would fail
    before = sorted(p.name for p in directory.iterdir())

    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("show must not open a socket")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setenv("FLEET_IDENTITY_DIRECTORY", str(directory))
    try:
        assert pd.main(["--show", "--json"]) == 0
    finally:
        directory.chmod(0o700)
        secret.chmod(0o600)
    assert sorted(p.name for p in directory.iterdir()) == before
    assert not (directory / pd.LOCK_FILE).exists()
    out = capsys.readouterr().out
    assert DEVICE_CODE not in out
    assert "PRIVATE KEY" not in out


def test_runs_as_a_module_without_a_console_script(tmp_path: Path, waiting: dict) -> None:
    import time

    write(tmp_path, waiting, at=time.time())
    env = {"PATH": os.environ.get("PATH", ""), "FLEET_IDENTITY_DIRECTORY": str(tmp_path)}
    probe = (
        "import runpy, sys\n"
        "sys.argv = ['pairing_device', '--show', '--json']\n"
        "try:\n"
        "    runpy.run_module('bagel_mcp.sink.publish.pairing_device', run_name='__main__')\n"
        "except SystemExit as exit_:\n"
        "    heavy = [m for m in ('mcp', 'duckdb', 'cryptography', 'pyarrow',\n"
        "             'bagel_mcp.server', 'paho') if m in sys.modules]\n"
        "    sys.stderr.write('heavy=' + ','.join(heavy) + '\\n')\n"
        "    raise SystemExit(exit_.code)\n"
    )
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and probe
        [sys.executable, "-c", probe],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["user_code"] == "BCDF-GH23"
    assert "heavy=\n" in result.stderr
    assert DEVICE_CODE not in result.stdout + result.stderr


def test_module_entry_point_exit_code_without_a_status_file(tmp_path: Path) -> None:
    env = {"PATH": os.environ.get("PATH", ""), "FLEET_IDENTITY_DIRECTORY": str(tmp_path / "x")}
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and module
        [sys.executable, "-m", "bagel_mcp.sink.publish.pairing_device", "--show", "--json"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 3
    assert json.loads(result.stdout)["state"] == "none"
    assert not (tmp_path / "x").exists()


def test_status_file_written_by_the_module_stays_owner_only(tmp_path: Path, waiting: dict) -> None:
    write(tmp_path, waiting)
    assert stat.S_IMODE((tmp_path / pd.STATUS_FILE).stat().st_mode) == 0o600


def test_identity_directory_matches_bagel_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp.settings import Settings

    monkeypatch.delenv("FLEET_IDENTITY_DIRECTORY", raising=False)
    field = Settings.model_fields["FLEET_IDENTITY_DIRECTORY"]
    assert str(pd.identity_directory()) == field.default
    # The show command's reader uses exactly this configuration.
    expected = {
        "case_sensitive": True,
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }
    assert {key: Settings.model_config[key] for key in expected} == expected
    monkeypatch.setenv("FLEET_IDENTITY_DIRECTORY", "/identity")
    assert pd.identity_directory() == Path("/identity")


def test_module_run_writes_nothing_on_a_fresh_host(tmp_path: Path, waiting: dict) -> None:
    import time

    home = tmp_path / "home"
    home.mkdir()
    identity = tmp_path / "identity"
    write(identity, waiting, at=time.time())
    home.chmod(0o500)  # a read-only home: creating ~/.cache/bagel would fail
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "FLEET_IDENTITY_DIRECTORY": str(identity),
    }
    probe = (
        "import runpy, sys\n"
        "sys.argv = ['pairing_device', '--show', '--json']\n"
        "try:\n"
        "    runpy.run_module('bagel_mcp.sink.publish.pairing_device', run_name='__main__')\n"
        "except SystemExit as exit_:\n"
        "    loaded = 'bagel_mcp.settings' in sys.modules\n"
        "    sys.stderr.write(f'settings_loaded={loaded}\\n')\n"
        "    raise SystemExit(exit_.code)\n"
    )
    try:
        result = subprocess.run(  # noqa: S603 -- fixed interpreter and probe
            [sys.executable, "-c", probe],
            cwd=tmp_path,
            env={**env, "PYTHONPATH": str(REPO)},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        home.chmod(0o700)
    assert result.returncode == 0, result.stderr
    assert "settings_loaded=False" in result.stderr
    assert json.loads(result.stdout)["user_code"] == "BCDF-GH23"
    assert list(home.iterdir()) == []


@pytest.mark.parametrize("display", ["keyed", "backoff", "installing"])
def test_working_states_exit_7_not_the_error_code(
    tmp_path: Path, waiting: dict, display: str
) -> None:
    write(tmp_path, waiting, shown=display)
    shown, code = pd.show(tmp_path, NOW + pd.STALE_AFTER_S)
    assert code == pd.EXIT_WORKING == 7
    assert code != pd.EXIT_ERROR
    assert shown["user_code"] is None
    _, stale_code = pd.show(tmp_path, NOW + pd.STALE_AFTER_S + 1)
    assert stale_code == pd.EXIT_STALE


# -- round 1 -------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["--json"], ["--show", "--bogus"], ["--bogus"], []])
def test_usage_errors_exit_1_never_a_status_code(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        pd.main(argv)
    assert exit_.value.code == pd.EXIT_ERROR == 1


def test_help_prints_usage_and_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        pd.main(["--help"])
    assert exit_.value.code == 1
    assert "--show" in capsys.readouterr().out


def test_module_usage_error_exits_1_not_2(tmp_path: Path) -> None:
    env = {"PATH": os.environ.get("PATH", ""), "FLEET_IDENTITY_DIRECTORY": str(tmp_path)}
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and module
        [sys.executable, "-m", "bagel_mcp.sink.publish.pairing_device", "--bogus"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1


def test_expired_pending_shows_no_code_and_exits_7(tmp_path: Path, waiting: dict) -> None:
    write(tmp_path, waiting, at=NOW + 600)  # fresh status, but expires_at == now
    shown, code = pd.show(tmp_path, NOW + 600)
    assert code == pd.EXIT_WORKING == 7
    assert shown["state"] == "pending"
    assert shown["user_code"] is None
    assert shown["verification_uri"] is None
    assert shown["stale"] is False
    shown, code = pd.show(tmp_path, NOW + 599)  # one second before expiry
    assert (code, shown["user_code"]) == (pd.EXIT_CODE_SHOWN, "BCDF-GH23")


def test_status_file_over_64_kib_is_invalid(tmp_path: Path, waiting: dict) -> None:
    write(tmp_path, waiting)
    path = tmp_path / pd.STATUS_FILE
    raw = path.read_text()
    path.write_text(raw[:-1] + " " * (pd.STATUS_MAX_BYTES - len(raw) + 1) + "}")
    assert path.stat().st_size == pd.STATUS_MAX_BYTES + 1
    shown, code = pd.show(tmp_path, NOW)
    assert (code, shown["state"]) == (pd.EXIT_ERROR, "none")
    path.write_text(raw[:-1] + " " * (pd.STATUS_MAX_BYTES - len(raw)) + "}")
    assert path.stat().st_size == pd.STATUS_MAX_BYTES
    assert pd.show(tmp_path, NOW)[1] == pd.EXIT_CODE_SHOWN


@pytest.mark.parametrize(
    "field",
    ["verification_uri", "updated_at", "expires_at", "user_code", "state", "fingerprint_display"],
)
def test_ansi_escape_in_a_status_field_never_reaches_the_terminal(
    tmp_path: Path, waiting: dict, field: str
) -> None:
    write(tmp_path, waiting)
    status = json.loads((tmp_path / pd.STATUS_FILE).read_text())
    status[field] = str(status[field]) + "\x1b]0;owned\x07\x1b[2J"
    (tmp_path / pd.STATUS_FILE).write_text(json.dumps(status))
    shown, code = pd.show(tmp_path, NOW)
    assert (code, shown["state"]) == (pd.EXIT_ERROR, "none")


def test_human_output_escapes_control_characters() -> None:
    shown = {key: None for key in pd.SHOW_KEYS} | {
        "state": "pending\x1b[2J",
        "user_code": "BCDF-GH23\x07",
        "stale": False,
    }
    text = "\n".join(pd._show_lines(shown))
    assert "\x1b" not in text
    assert "\x07" not in text
    assert "\\x1b[2J" in text
    assert "\\x07" in text


def test_status_written_before_the_diagnostic_key_still_reads(
    tmp_path: Path, waiting: dict
) -> None:
    write(tmp_path, waiting)
    status = json.loads((tmp_path / pd.STATUS_FILE).read_text())
    del status["diagnostic"]  # the previous key set
    (tmp_path / pd.STATUS_FILE).write_text(json.dumps(status))
    shown, code = pd.show(tmp_path, NOW)
    assert (code, shown["user_code"]) == (pd.EXIT_CODE_SHOWN, "BCDF-GH23")
    assert pd.read_status(tmp_path)["diagnostic"] is None


def test_unknown_status_keys_are_still_refused(tmp_path: Path, waiting: dict) -> None:
    write(tmp_path, waiting)
    status = json.loads((tmp_path / pd.STATUS_FILE).read_text())
    status["surprise"] = 1
    (tmp_path / pd.STATUS_FILE).write_text(json.dumps(status))
    assert pd.show(tmp_path, NOW)[1] == pd.EXIT_ERROR
