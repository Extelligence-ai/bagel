"""Device-pairing worker end to end against the TEST-ONLY HTTPS fake (virtual time)."""

import json
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from filelock import FileLock

from bagel_mcp.sink.publish import identity
from bagel_mcp.sink.publish import pairing_device as pd
from bagel_mcp.sink.publish import pairing_device_http as client
from bagel_mcp.sink.publish import pairing_device_worker as worker_mod
from test.sink.publish._fake_device_enroll import FakeConnectProxy, FakeServer, Injected

BOOT = "11111111-2222-4333-8444-555555555555"
OTHER_BOOT = "99999999-8888-4777-8666-555555555555"
REPO = Path(__file__).resolve().parents[3]


class VirtualTime:
    """One clock for the worker and the fake; waiting advances it instantly."""

    def __init__(self) -> None:
        self.wall = time.time()
        self.mono = 10_000.0
        self.boot = BOOT
        self.process = "worker-1"
        self.waits: list[float] = []

    def clock(self) -> pd.Clock:
        return pd.Clock(self.wall, self.mono, self.boot, self.process, pd.CLOCK_SOURCE_BOOTTIME)

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        self.wall += seconds
        self.mono += seconds
        return False


@pytest.fixture
def server() -> Iterator[FakeServer]:
    with FakeServer() as running:
        yield running


@pytest.fixture
def vt(server: FakeServer) -> VirtualTime:
    virtual = VirtualTime()
    server.fake.clock = lambda: virtual.wall
    return virtual


@pytest.fixture(autouse=True)
def no_proxy_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def make_worker(server: FakeServer, vt: VirtualTime, directory: Path) -> worker_mod.DeviceWorker:
    return worker_mod.DeviceWorker(
        directory,
        server.url,
        http_options={"context": server.client_context()},
        clock=vt.clock,
        wait=vt.wait,
        rng=lambda: 0.5,
        activate=lambda: True,
    )


def steps(worker: worker_mod.DeviceWorker, vt: VirtualTime, count: int = 1) -> float | None:
    """Run ``count`` steps, advancing virtual time by each returned delay."""
    delay = None
    for _ in range(count):
        delay = worker.step()
        if delay:
            vt.wait(delay)
    return delay


def confirm(server: FakeServer, state: dict, tenant: str = "acme") -> bool:
    review = server.fake.lookup(state["user_code"])
    return server.fake.confirm(review, state["public_key_sha256"], True, tenant, "asset-1")


def start_requests(server: FakeServer) -> int:
    return sum(1 for _, path, _, _ in server.fake.requests if path.endswith(pd.START_PATH))


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "identity"


# -- full flow ----------------------------------------------------------------------


def test_full_flow_installs_and_cleans_up(
    server: FakeServer, vt: VirtualTime, directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    worker = make_worker(server, vt, directory)
    with caplog.at_level(logging.WARNING), worker.session():
        steps(worker, vt)  # nonce + start
        pending = worker.state
        assert worker.display == "pending"
        shown, code = pd.show(directory, time.time())
        assert (code, shown["user_code"]) == (0, pending["user_code"])
        assert confirm(server, pending)
        steps(worker, vt)  # poll -> issued -> install
    assert worker.display == pd.ENROLLED
    assert identity.load_identity(directory).robot == "acme/robot-1"
    assert identity.load_identity(directory).credential_generation == 1
    assert not (directory / pd.STATE_FILE).exists()
    assert pd.show(directory, time.time())[1] == pd.EXIT_ENROLLED
    assert pending["user_code"] in caplog.text  # the banner
    assert pending["device_code"] not in caplog.text
    assert "PRIVATE KEY" not in caplog.text


def test_expiry_refreshes_with_the_same_key(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        first = worker.state
        vt.wait(601)
        steps(worker, vt)  # resume refreshes, then a new start
        second = worker.state
    assert second["state"] == pd.WAITING
    assert second["public_key_sha256"] == first["public_key_sha256"]
    assert second["pairing_id"] != first["pairing_id"]
    assert server.fake.lookup(first["user_code"]) is None  # superseded


def test_wrong_code_leaves_the_robot_waiting(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        assert server.fake.lookup("BCDF-GH23") is None
        steps(worker, vt, 3)
    assert worker.display == "pending"


def test_confirm_without_the_fingerprint_never_issues(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        state = worker.state
        review = server.fake.lookup(state["user_code"])
        assert not server.fake.confirm(review, "0" * 64, True, "acme", "a")
        assert not server.fake.confirm(None, state["public_key_sha256"], True, "acme", "a")
        steps(worker, vt, 2)
    assert worker.display == "pending"
    assert not identity.is_enrolled(directory)


def test_tenant_is_bound_only_at_confirm(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt, 2)
        pending = server.fake.by_pairing[worker.state["pairing_id"]]
        assert pending.tenant is None
        assert all(b"tenant" not in raw for _, _, _, raw in server.fake.requests)
        confirm(server, worker.state, tenant="acme")
        assert pending.tenant == "acme"


def test_code_used_twice_installs_once(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        state = worker.state
        assert confirm(server, state)
        assert not confirm(server, state, tenant="evil")
        steps(worker, vt)
    assert identity.load_identity(directory).tenant == "acme"


# -- rate limits -----------------------------------------------------------------------


def test_rate_limited_poll_keeps_the_request_and_backs_off(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        pairing_id = worker.state["pairing_id"]
        server.fake.inject(
            pd.POLL_PATH, Injected(429, b'{"error":"rate_limited"}', {"Retry-After": "30"})
        )
        delay = worker.step()
        assert delay >= 30
        assert worker.state["pairing_id"] == pairing_id
        assert worker.state["failures"] == 1
        # The code is still valid during poll backoff: keep showing it.
        shown, code = pd.show(directory, time.time())
        assert (shown["state"], code) == ("pending", pd.EXIT_CODE_SHOWN)
        assert shown["user_code"] == worker.state["user_code"]


def test_shared_nat_workers_keep_their_requests_and_both_pair(
    server: FakeServer, vt: VirtualTime, tmp_path: Path
) -> None:
    workers = [make_worker(server, vt, tmp_path / f"robot-{n}" / "identity") for n in (1, 2)]
    for worker in workers:
        with worker.session():
            steps(worker, vt)
    ids = [worker.state["pairing_id"] for worker in workers]
    for _ in range(2):
        server.fake.inject(
            pd.POLL_PATH, Injected(429, b'{"error":"rate_limited"}', {"Retry-After": "20"})
        )
    for worker in workers:
        with worker.session():
            worker.step()
            assert worker.state["failures"] == 1
    assert [worker.state["pairing_id"] for worker in workers] == ids
    for worker in workers:
        confirm(server, worker.state, tenant="lab")
        with worker.session():
            steps(worker, vt)
        assert worker.display == pd.ENROLLED


# -- conflict, reboot, 413, budget ------------------------------------------------------


def test_conflict_recovers_the_known_request(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        confirm(server, worker.state)  # confirmed, but the robot misses it
        vt.wait(601)  # local deadline passes: the robot refreshes and gets 409
        steps(worker, vt)
        assert worker.state.get("recovering") is True
        steps(worker, vt)  # the one recovery poll replays the issued identity
    assert worker.display == pd.ENROLLED


def test_reboot_expires_the_code_and_refreshes(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        before = worker.state
    vt.boot, vt.process, vt.mono = OTHER_BOOT, "worker-2", 5.0
    rebooted = make_worker(server, vt, directory)
    with rebooted.session():
        steps(rebooted, vt)
        after = rebooted.state
        assert after["public_key_sha256"] == before["public_key_sha256"]
        assert after["pairing_id"] != before["pairing_id"]
        confirm(server, after)
        steps(rebooted, vt)
    assert rebooted.display == pd.ENROLLED


def test_413_survives_a_restart_and_only_pair_new_clears_it(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    server.fake.start_limit = 100
    worker = make_worker(server, vt, directory)
    with worker.session():
        assert steps(worker, vt) is None
    assert worker.display == pd.STOPPED_DENIED
    assert start_requests(server) == 1
    assert pd.show(directory, time.time())[1] == pd.EXIT_DENIED
    restarted = make_worker(server, vt, directory)
    with restarted.session():
        for _ in range(3):
            assert restarted.step() is None
    assert start_requests(server) == 1  # never resent after the restart
    assert pd.load_state(directory)["rejected_413"]["operation"] == "start"
    message, code = pd.request_new(directory, time.time())
    assert code == 0
    assert "Cleared" in message
    assert "rejected_413" not in pd.load_state(directory)
    server.fake.start_limit = 8192
    with restarted.session():
        steps(restarted, vt)
    assert restarted.display == "pending"


def test_pair_new_is_queued_for_a_running_worker(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    server.fake.start_limit = 100
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        message, code = pd.request_new(directory, time.time())
        assert (code, message.startswith("Queued")) == (0, True)
        assert (directory / pd.NEW_REQUEST_FILE).exists()
        server.fake.start_limit = 8192
        steps(worker, vt)
    assert not (directory / pd.NEW_REQUEST_FILE).exists()
    assert worker.display == "pending"


def test_budget_failure_stops_with_a_fixed_diagnostic(
    server: FakeServer,
    vt: VirtualTime,
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def too_large(*_args: object, **_kwargs: object) -> None:
        raise client.RequestTooLargeError("too large")

    monkeypatch.setattr(client, "post_start", too_large)
    worker = make_worker(server, vt, directory)
    with caplog.at_level(logging.WARNING), worker.session():
        assert worker.step() is None
    assert worker.display == pd.STOPPED_DENIED
    assert pd.load_state(directory)["stop_reason"] == "start budget exceeded"
    assert "Device pairing: start budget exceeded." in caplog.text


# -- proxy, locks, directory ----------------------------------------------------------------


def test_worker_pairs_through_an_https_proxy(
    server: FakeServer, vt: VirtualTime, directory: Path, no_proxy_env: pytest.MonkeyPatch
) -> None:
    with FakeConnectProxy() as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url)
        worker = make_worker(server, vt, directory)
        with worker.session():
            steps(worker, vt)
            confirm(server, worker.state)
            steps(worker, vt)
        assert worker.display == pd.ENROLLED
        assert len(proxy.requests) >= 3  # nonce, start, poll: all tunnelled


def test_unsafe_identity_directory_disables_the_worker(
    server: FakeServer,
    vt: VirtualTime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    directory = tmp_path / "identity"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    worker = make_worker(server, vt, directory)
    attempts: list[float] = []

    def stop_after_two(seconds: float) -> bool:
        attempts.append(seconds)
        if len(attempts) == 2:
            worker.stop()
        return False

    worker.wait = stop_after_two
    with caplog.at_level(logging.ERROR):
        worker.run()  # retried on the 60 s cadence, never killed
    assert attempts == [worker_mod.STATUS_REFRESH_S] * 2
    assert caplog.text.count("Device pairing waits") == 1  # ERROR once, then quietly
    assert "owned by uid" in caplog.text  # the parent is checked first
    assert server.fake.requests == []


def test_world_writable_parent_is_refused(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    try:
        with pytest.raises(pd.UnsafeIdentityDirectoryError, match="world-writable"):
            pd.check_identity_directory(shared / "identity")
        shared.chmod(0o1777)  # world-writable with the sticky bit, like /tmp: refused too
        with pytest.raises(pd.UnsafeIdentityDirectoryError, match="world-writable"):
            pd.check_identity_directory(shared / "identity")
    finally:
        shared.chmod(0o700)


def test_symlinked_parent_is_judged_by_its_target(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    bagel = tmp_path / "bagel"
    bagel.symlink_to(data)  # a symlink's own mode is 0777 on Linux
    pd.check_identity_directory(bagel / "identity")
    pd.acquire_lock(bagel / "identity").release()
    data.chmod(0o777)
    try:
        with pytest.raises(pd.UnsafeIdentityDirectoryError, match="world-writable"):
            pd.check_identity_directory(bagel / "identity")
    finally:
        data.chmod(0o700)


def test_parent_owned_by_another_user_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)  # we are "someone else"
    with pytest.raises(pd.UnsafeIdentityDirectoryError, match="parent .* owned by uid"):
        pd.check_identity_directory(tmp_path / "identity")


def test_directory_swapped_while_locking_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "identity"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(pd, "check_identity_directory", lambda _d: (0, 0))
    with pytest.raises(pd.UnsafeIdentityDirectoryError, match="changed while locking"):
        pd.acquire_lock(directory)


def test_own_symlink_is_followed_and_checked(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "identity"
    link.symlink_to(real)
    pd.check_identity_directory(link)  # owned by us: fine
    lock = pd.acquire_lock(link)
    lock.release()
    assert stat.S_IMODE(real.stat().st_mode) == 0o700


def test_foreign_symlink_is_never_followed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "identity"
    link.symlink_to(real)
    original = os.lstat

    def foreign_lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        result = original(path, *args, **kwargs)
        if str(path) == str(link):
            values = list(result)
            values[stat.ST_UID] = os.geteuid() + 1
            return os.stat_result(values)
        return result

    monkeypatch.setattr(os, "lstat", foreign_lstat)
    with pytest.raises(pd.UnsafeIdentityDirectoryError, match="symlink owned by another user"):
        pd.check_identity_directory(link)


# -- liveness and flag --------------------------------------------------------------------------


def test_status_is_refreshed_at_least_every_60_seconds(
    server: FakeServer, vt: VirtualTime, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        writes: list[str] = []
        real_write = pd.write_status

        def counting(*args: object, **kwargs: object) -> None:
            writes.append(args[3] if len(args) > 3 else "")
            real_write(*args, **kwargs)

        monkeypatch.setattr(pd, "write_status", counting)
        vt.waits.clear()
        worker._sleep(130)
    assert vt.waits == [60, 60, 10]
    assert len(writes) == 3


def test_flag_off_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", False)
    monkeypatch.setattr(worker_mod, "_WORKER", None)
    before = threading.active_count()
    assert worker_mod.start_background() is None
    assert threading.active_count() == before


def test_boot_hook_does_nothing_and_imports_nothing_with_the_flag_off(tmp_path: Path) -> None:
    probe = (
        "import sys\n"
        "from bagel_mcp import server\n"
        "calls = []\n"
        "server._optional_fleet_action = lambda *a: calls.append(a)\n"
        "server._start_device_pairing()\n"
        "prefix = 'bagel_mcp.sink.publish.pairing_device'\n"
        "loaded = sorted(m for m in sys.modules if m.startswith(prefix))\n"
        "print(json.dumps({'calls': calls, 'loaded': loaded}))\n"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "FLEET_PAIRING_DEVICE_ENABLED": "false",
    }
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and probe
        [sys.executable, "-c", "import json\n" + probe],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report == {"calls": [], "loaded": []}


def test_boot_hook_starts_the_worker_with_the_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp import server
    from bagel_mcp.settings import settings

    calls: list[tuple] = []
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    monkeypatch.setattr(server, "_optional_fleet_action", lambda *args: calls.append(args))
    server._start_device_pairing()
    assert calls == [("pairing_device_worker", "start_background")]


# -- the configured service changes --------------------------------------------------------


def test_service_change_never_sends_a_pending_request_elsewhere(
    server: FakeServer, vt: VirtualTime, directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        pending = worker.state
    with FakeServer() as other:
        moved = make_worker(other, vt, directory)
        with caplog.at_level(logging.WARNING), moved.session():
            assert moved.step() is None
            assert moved.step() is None
        assert other.fake.requests == []  # nothing of the old pairing reaches it
    assert "configured service changed" in caplog.text
    assert pending["device_code"] not in caplog.text
    saved = pd.load_state(directory)
    assert (saved["pairing_id"], saved["enroll_url"]) == (pending["pairing_id"], server.url)
    assert (saved["state"], saved["stop_reason"]) == (pd.STOPPED_DENIED, pd.STOP_SERVICE_CHANGED)
    shown, code = pd.show(directory, time.time())
    assert code == pd.EXIT_DENIED
    assert shown["user_code"] is None  # the old code is never offered
    status = json.loads((directory / pd.STATUS_FILE).read_text())
    assert status["diagnostic"] == pd.STOP_SERVICE_CHANGED


def test_pair_new_after_a_service_change_drops_the_old_request(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        old = worker.state
    with FakeServer() as other:
        other.fake.clock = lambda: vt.wall
        moved = make_worker(other, vt, directory)
        with moved.session():
            moved.step()
        message, code = pd.request_new(directory, time.time())
        assert code == 0
        assert "last_request" not in pd.load_state(directory)
        with moved.session():
            steps(moved, vt)
        assert moved.display == "pending"
        assert moved.state["enroll_url"] == other.url
        assert moved.state["public_key_sha256"] != old["public_key_sha256"]  # new key


def test_service_change_before_any_request_starts_over_for_the_new_service(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    directory.mkdir(mode=0o700)
    pd.save_state(directory, pd.new_attempt(directory, "https://old.example"))
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
    assert worker.state["enroll_url"] == server.url
    assert worker.display == "pending"


# -- round 2: the shared .pairing.lock is per step ---------------------------------------


def _cli_install(directory: Path) -> None:
    """Install an identity the way the CLI or browser flow would (its own key)."""
    from bagel_mcp.sink.publish import pairing
    from test.sink.publish.test_pairing import CODE, response

    with FileLock(str(directory / worker_mod.BROWSER_LOCK), thread_local=False):
        pending = pairing.prepare(directory, "https://fleet.example", CODE)
        pairing.install(directory, pending, response(pending))


def test_pairing_lock_is_free_between_steps(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    from filelock import Timeout

    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        with pytest.raises(Timeout):
            pd.acquire_lock(directory)  # the device lock stays for the lifetime
        shared = FileLock(str(directory / worker_mod.BROWSER_LOCK), thread_local=False)
        shared.acquire(timeout=0)  # .pairing.lock is free between steps
        shared.release()


def test_contention_waits_without_a_new_request_rekey_or_deadline_change(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        before = dict(worker.state)
        requests = len(server.fake.requests)
        shared = FileLock(str(directory / worker_mod.BROWSER_LOCK), thread_local=False)
        shared.acquire()
        try:
            assert worker.step() == worker_mod.STATUS_REFRESH_S
            assert pd.load_state(directory) == before
            assert len(server.fake.requests) == requests
            status = json.loads((directory / pd.STATUS_FILE).read_text())
            assert status["diagnostic"] == "another pairing method is in progress"
        finally:
            shared.release()
        steps(worker, vt)
        assert worker.state["pairing_id"] == before["pairing_id"]
        assert worker.state["deadline_mono"] == before["deadline_mono"]


def test_cli_winning_between_polls_is_never_overwritten(
    server: FakeServer, vt: VirtualTime, directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        device = worker.state
        _cli_install(directory)  # between two device steps
        confirm(server, device)  # the device request is approved too
        cli_cert = (directory / "robot.crt").read_bytes()
        with caplog.at_level(logging.WARNING):
            assert worker.step() is None
    assert worker.display == pd.ENROLLED
    assert (directory / "robot.crt").read_bytes() == cli_cert
    assert identity.load_identity(directory).tenant == "tenant"  # the CLI's identity
    assert "enrolled by another method" in caplog.text
    assert not (directory / pd.STATE_FILE).exists()


def test_device_winning_first_blocks_the_cli(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        confirm(server, worker.state)
        steps(worker, vt)
    assert worker.display == pd.ENROLLED
    device_cert = (directory / "robot.crt").read_bytes()
    with pytest.raises(ValueError, match="already enrolled"):
        _cli_install(directory)
    assert (directory / "robot.crt").read_bytes() == device_cert


def test_duplicate_device_worker_never_runs(
    server: FakeServer, vt: VirtualTime, directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = make_worker(server, vt, directory)
    with first.session():
        steps(first, vt)
        requests = len(server.fake.requests)
        second = make_worker(server, vt, directory)

        def stop_now(_seconds: float) -> bool:
            second.stop()
            return True

        second.wait = stop_now
        with caplog.at_level(logging.WARNING):
            second.run()
        assert len(server.fake.requests) == requests
        assert "another device-pairing worker" in caplog.text


def test_stale_issued_response_never_replaces_the_winner(
    server: FakeServer,
    vt: VirtualTime,
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bagel_mcp.sink.publish import pairing

    real_install = pairing.install

    def token_enrolment_wins_first(*args: object, **kwargs: object) -> None:
        # A first-boot token enrolment commits (enrollment_lock only) between
        # the device poll and its install.
        pending = pairing.prepare(
            directory, "https://fleet.example", "pair_" + "c" * 32 + "." + "d" * 64
        )
        from test.sink.publish.test_pairing import response

        real_install(directory, pending, response(pending))
        real_install(*args, **kwargs)

    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        confirm(server, worker.state)
        monkeypatch.setattr(pairing, "install", token_enrolment_wins_first)
        assert worker.step() == worker_mod.ERROR_BACKOFF_S  # install refused
        monkeypatch.setattr(pairing, "install", real_install)
        winner = (directory / "robot.crt").read_bytes()
        assert worker.step() is None
    assert worker.display == pd.ENROLLED
    assert (directory / "robot.crt").read_bytes() == winner  # exactly one installation


def test_recovery_poll_shows_no_code_and_no_banner(
    server: FakeServer, vt: VirtualTime, directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        confirm(server, worker.state)
        vt.wait(601)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            steps(worker, vt)  # refresh -> 409 -> one recovery poll scheduled
        assert worker.state.get("recovering") is True
        assert worker.display == "backoff"
        assert "Pair this robot" not in caplog.text
        assert pd.show(directory, time.time())[0]["user_code"] is None


def test_other_start_errors_get_their_own_stop_reason(
    server: FakeServer, vt: VirtualTime, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise ValueError("signing failed")

    monkeypatch.setattr(pd, "start_request", broken)
    worker = make_worker(server, vt, directory)
    with worker.session():
        assert worker.step() is None
    assert pd.load_state(directory)["stop_reason"] == pd.STOP_START_INVALID


def test_refused_proxy_is_named_in_the_status_file(
    server: FakeServer, vt: VirtualTime, directory: Path, no_proxy_env: pytest.MonkeyPatch
) -> None:
    with FakeConnectProxy("refuse") as proxy:
        no_proxy_env.setenv("HTTPS_PROXY", proxy.url)
        worker = make_worker(server, vt, directory)
        with worker.session():
            worker.step()
    status = json.loads((directory / pd.STATUS_FILE).read_text())
    assert status["diagnostic"] == "proxy refused the tunnel"
    assert status["state"] == "backoff"


def test_start_background_skips_an_enrolled_robot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.settings import settings

    directory = tmp_path / "identity"
    directory.mkdir(mode=0o700)
    _cli_install(directory)
    monkeypatch.setattr(settings, "FLEET_PAIRING_DEVICE_ENABLED", True)
    monkeypatch.setattr(settings, "FLEET_ENROLL_URL", "https://fleet.example")
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(directory))
    monkeypatch.setattr(worker_mod, "_WORKER", None)
    assert worker_mod.start_background() is None


def test_main_with_the_flag_unset_starts_no_thread_and_touches_nothing(tmp_path: Path) -> None:
    identity_dir = tmp_path / "identity"
    probe = (
        "import json, socket, sys, threading\n"
        "connects = []\n"
        "real_connect = socket.socket.connect\n"
        "def spy(self, address):\n"
        "    connects.append(str(address))\n"
        "    return real_connect(self, address)\n"
        "socket.socket.connect = spy\n"
        "from bagel_mcp import mcp_compat, server\n"
        "mcp_compat.run_server = lambda *a, **k: None\n"
        "server.main([])\n"
        "prefix = 'bagel_mcp.sink.publish.pairing_device'\n"
        "print(json.dumps({\n"
        "    'threads': sorted(t.name for t in threading.enumerate() if 'pairing' in t.name),\n"
        "    'loaded': sorted(m for m in sys.modules if m.startswith(prefix)),\n"
        "    'connects': connects,\n"
        "}))\n"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "FLEET_IDENTITY_DIRECTORY": str(identity_dir),
        "FLEET_ENROLL_URL": "https://127.0.0.1:9",
    }  # FLEET_PAIRING_DEVICE_ENABLED deliberately unset: the default
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and probe
        [sys.executable, "-c", probe],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report == {"threads": [], "loaded": [], "connects": []}
    assert not identity_dir.exists()


# -- round 3 ----------------------------------------------------------------------------


def test_service_change_keeps_a_conflict_and_its_evidence(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        known = worker.state
    conflicted = pd.after_start(
        pd.after_poll(known, pd.Outcome(pd.EXPIRED), lambda: 0.5).state,
        409,
        {"error": "pairing_conflict"},
        {},
        vt.clock(),
        lambda: 0.5,
    )
    stopped = pd.after_poll(conflicted.state, pd.Outcome(pd.EXPIRED), lambda: 0.5).state
    assert stopped["state"] == pd.STOPPED_CONFLICT
    pd.save_state(directory, stopped)
    with FakeServer() as other:
        moved = make_worker(other, vt, directory)
        with moved.session():
            assert moved.step() is None
        assert other.fake.requests == []
    saved = pd.load_state(directory)
    assert saved["state"] == pd.STOPPED_CONFLICT
    assert saved["last_request"]["pairing_id"] == known["pairing_id"]
    assert saved["stop_reason"] == pd.STOP_SERVICE_CHANGED
    assert pd.show(directory, time.time())[1] == pd.EXIT_CONFLICT
    message, code = pd.request_new(directory, time.time())
    assert code == pd.EXIT_ERROR  # pair --new never discards conflict evidence
    assert pd.load_state(directory)["last_request"]["pairing_id"] == known["pairing_id"]


def test_service_change_during_a_recovery_poll_becomes_a_conflict(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        confirm(server, worker.state)
        vt.wait(601)
        steps(worker, vt)  # refresh -> 409 -> a recovery poll is scheduled
        recovering = worker.state
        assert recovering.get("recovering") is True
    with FakeServer() as other:
        moved = make_worker(other, vt, directory)
        with moved.session():
            moved.step()
    saved = pd.load_state(directory)
    assert saved["state"] == pd.STOPPED_CONFLICT
    assert saved["last_request"]["pairing_id"] == recovering["pairing_id"]
    assert "recovering" not in saved


def test_code_is_hidden_while_another_method_holds_the_lock(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    worker = make_worker(server, vt, directory)
    with worker.session():
        steps(worker, vt)
        assert pd.show(directory, time.time())[1] == pd.EXIT_CODE_SHOWN
        shared = FileLock(str(directory / worker_mod.BROWSER_LOCK), thread_local=False)
        with shared.acquire(timeout=0):
            worker.step()
            shown, code = pd.show(directory, time.time())
            assert (shown["state"], code) == ("backoff", pd.EXIT_WORKING)
            assert shown["user_code"] is None
        steps(worker, vt)  # the lock is free again: the code is shown again
        assert pd.show(directory, time.time())[1] == pd.EXIT_CODE_SHOWN


def test_start_up_problem_logs_error_once_then_quietly(
    server: FakeServer,
    vt: VirtualTime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    directory = tmp_path / "identity"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    worker = make_worker(server, vt, directory)
    attempts: list[float] = []

    def stop_after_three(seconds: float) -> bool:
        attempts.append(seconds)
        if len(attempts) == 3:
            worker.stop()
        return False

    worker.wait = stop_after_three
    with caplog.at_level(logging.INFO):
        worker.run()
    levels = [r.levelno for r in caplog.records if "Device pairing waits" in r.getMessage()]
    assert levels == [logging.ERROR, logging.INFO, logging.INFO]


def test_streams_reload_after_the_pairing_lock_is_released(
    server: FakeServer, vt: VirtualTime, directory: Path
) -> None:
    from filelock import Timeout

    seen: list[bool] = []

    def activate() -> bool:
        shared = FileLock(str(directory / worker_mod.BROWSER_LOCK), thread_local=False)
        try:
            shared.acquire(timeout=0)
        except Timeout:
            seen.append(False)
            return True
        shared.release()
        seen.append(True)
        return True

    worker = make_worker(server, vt, directory)
    worker.activate = activate
    with worker.session():
        steps(worker, vt)
        confirm(server, worker.state)
        steps(worker, vt)
    assert seen == [True]
    assert worker.display == pd.ENROLLED


def test_acquire_lock_rechecks_a_directory_created_by_someone_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "identity"
    real_mkdir = Path.mkdir

    def racing_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self == directory:
            real_mkdir(self)  # "another user" wins the race...
            self.chmod(0o777)  # ...with a directory anyone can write
            raise FileExistsError(str(self))
        real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    with pytest.raises(pd.UnsafeIdentityDirectoryError, match="group or other"):
        pd.acquire_lock(directory)
    assert not (directory / pd.LOCK_FILE).exists()  # refused before the first write
    directory.chmod(0o700)


def test_acquire_lock_rechecks_the_owner_after_a_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "identity"
    real_mkdir = Path.mkdir
    real_euid = os.geteuid()

    def racing_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self == directory:
            real_mkdir(self, mode=0o700)
            # From here on the directory looks owned by "someone else".
            monkeypatch.setattr(os, "geteuid", lambda: real_euid + 1)
            raise FileExistsError(str(self))
        real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    with pytest.raises(pd.UnsafeIdentityDirectoryError, match="owned by uid"):
        pd.acquire_lock(directory)
    assert not (directory / pd.LOCK_FILE).exists()
