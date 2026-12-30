"""Owned-output collection, scratch verification and opt-in worker wiring."""

from __future__ import annotations

import hashlib
import os
import stat
import threading
from pathlib import Path

import pytest

from bagel_mcp.sink.publish.applications import main as worker
from bagel_mcp.sink.publish.trials import scratch
from bagel_mcp.sink.publish.trials.collect import collect
from bagel_mcp.sink.publish.trials.isolation import IsolationError

LIMITS = {"output_files": 10, "output_file_bytes": 1000, "output_total_bytes": 2500}


def test_collect_copies_regular_files_and_hashes_copied_bytes(tmp_path: Path) -> None:
    out, dest = tmp_path / "out", tmp_path / "dest"
    (out / "sub").mkdir(parents=True)
    (out / "a.txt").write_bytes(b"alpha")
    (out / "sub" / "b.bin").write_bytes(b"\x00" * 10)
    result = collect(out, dest, LIMITS)
    assert sorted(f["path"] for f in result.files) == ["a.txt", "sub/b.bin"]
    first = next(f for f in result.files if f["path"] == "a.txt")
    assert first["sha256"] == hashlib.sha256(b"alpha").hexdigest()
    assert result.copied_bytes == 15
    assert stat.S_IMODE((dest / "a.txt").stat().st_mode) == 0o400
    assert not result.truncated and result.rejected_entries == 0


def test_collect_refuses_links_specials_and_bad_names(tmp_path: Path) -> None:
    out, dest = tmp_path / "out", tmp_path / "dest"
    out.mkdir()
    secret = tmp_path / "robot.key"
    secret.write_text("SECRET")
    (out / "link").symlink_to(secret)
    (out / "dirlink").symlink_to(tmp_path)
    (out / "hard").write_text("x")
    os.link(out / "hard", out / "hard2")  # both names now have st_nlink == 2
    os.mkfifo(out / "fifo")
    (out / "bad name").write_text("x")
    result = collect(out, dest, LIMITS)
    assert result.files == []
    assert result.rejected_entries == 6
    assert not any("SECRET" in p.read_text() for p in dest.rglob("*") if p.is_file())


def test_collect_counts_bytes_actually_copied(tmp_path: Path) -> None:
    out, dest = tmp_path / "out", tmp_path / "dest"
    out.mkdir()
    sparse = out / "sparse"
    with sparse.open("wb") as handle:  # st_size says 1 MB; only bytes read count
        handle.truncate(10**6)
    (out / "ok").write_bytes(b"y" * 900)
    result = collect(out, dest, LIMITS)
    assert [f["path"] for f in result.files] == ["ok"]
    assert result.truncated
    assert not (dest / "sparse").exists()


def test_collect_total_and_count_limits(tmp_path: Path) -> None:
    out, dest = tmp_path / "out", tmp_path / "dest"
    out.mkdir()
    for n in range(4):
        (out / f"f{n}").write_bytes(b"z" * 900)
    result = collect(out, dest, LIMITS)
    assert result.copied_bytes <= LIMITS["output_total_bytes"]
    assert len(result.files) == 2 and result.truncated
    many = tmp_path / "many"
    many.mkdir()
    for n in range(12):
        (many / f"m{n}").write_bytes(b"1")
    result = collect(many, tmp_path / "dest2", LIMITS)
    assert len(result.files) == LIMITS["output_files"] and result.truncated


def test_collect_depth_limit(tmp_path: Path) -> None:
    out = tmp_path / "out"
    deep = out / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    (deep / "x").write_text("x")
    (out / "a" / "y").write_text("y")
    result = collect(out, tmp_path / "dest", LIMITS)
    assert [f["path"] for f in result.files] == ["a/y"]
    assert result.rejected_entries == 1


def test_collect_missing_or_symlinked_source(tmp_path: Path) -> None:
    assert collect(tmp_path / "absent", tmp_path / "d1", LIMITS).files == []
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "f").write_text("f")
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    assert collect(tmp_path / "alias", tmp_path / "d2", LIMITS).files == []


# --- scratch verification ------------------------------------------------------------------

LOOP = "36 25 7:3 / {mp} rw,relatime shared:1 - ext4 /dev/loop3 rw\n"
DOCKER_RESOLV = (
    "40 25 0:30 /var/lib/docker/containers/"
    + "c" * 64
    + "/resolv.conf /etc/resolv.conf rw - ext4 /dev/sda1 rw\n"
)


class SelfEngine:
    def __init__(self, source: str) -> None:
        self.source = source

    def inspect(self, kind: str, name: str) -> dict:
        assert (kind, name) == ("container", "c" * 64)
        return {
            "Mounts": [{"Type": "bind", "Source": self.source, "Destination": "/trial-scratch"}]
        }


@pytest.fixture
def separate_devices(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    real_stat = os.stat

    def fake_stat(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if str(path) == "/trial-scratch":
            return os.stat_result((stat.S_IFDIR | 0o755, 0, 999, 2, 0, 0, 0, 0, 0, 0))
        return real_stat(path, *args, **kwargs)

    class Vfs:
        f_blocks, f_frsize = 1024, 4096

    monkeypatch.setattr(scratch.os, "stat", fake_stat)
    monkeypatch.setattr(scratch.os, "statvfs", lambda path: Vfs())
    return tmp_path / "state"


def test_scratch_self_inspect_passes(separate_devices: Path) -> None:
    scratch.verify(
        SelfEngine("/var/lib/bagel/trial-scratch"),
        "/var/lib/bagel/trial-scratch",
        "/trial-scratch",
        2**30,
        (separate_devices,),
        "/var/lib/docker",
        in_container=True,
        mountinfo=DOCKER_RESOLV + LOOP.format(mp="/trial-scratch"),
    )


@pytest.mark.parametrize(
    ("source", "mountinfo", "root", "maximum", "message"),
    [
        (
            "/elsewhere",
            DOCKER_RESOLV + LOOP.format(mp="/trial-scratch"),
            "/var/lib/docker",
            2**30,
            "scratch_host_path",
        ),
        (
            "/var/lib/bagel/trial-scratch",
            LOOP.format(mp="/trial-scratch"),
            "/var/lib/docker",
            2**30,
            "own container",
        ),
        ("/var/lib/bagel/trial-scratch", DOCKER_RESOLV, "/var/lib/docker", 2**30, "separate mount"),
        (
            "/var/lib/bagel/trial-scratch",
            DOCKER_RESOLV + LOOP.format(mp="/trial-scratch").replace("ext4", "xfs"),
            "/var/lib/docker",
            2**30,
            "loop-mounted ext4",
        ),
        (
            "/var/lib/bagel/trial-scratch",
            DOCKER_RESOLV + LOOP.format(mp="/trial-scratch").replace("/dev/loop3", "/dev/sda1"),
            "/var/lib/docker",
            2**30,
            "loop-mounted ext4",
        ),
        (
            "/var/lib/bagel/trial-scratch",
            DOCKER_RESOLV + LOOP.format(mp="/trial-scratch"),
            "/var/lib/docker",
            2**20,
            "larger",
        ),
        (
            "/var/lib/bagel/trial-scratch",
            DOCKER_RESOLV + LOOP.format(mp="/trial-scratch"),
            "/var/lib/bagel",
            2**30,
            "engine data root",
        ),
        (
            "/var/lib/docker/x",
            DOCKER_RESOLV + LOOP.format(mp="/trial-scratch"),
            "/var/lib/docker",
            2**30,
            "engine data root",
        ),
    ],
)
def test_scratch_refusals(  # noqa: PLR0913
    separate_devices: Path, source: str, mountinfo: str, root: str, maximum: int, message: str
) -> None:
    host_path = source if "docker/x" in source else "/var/lib/bagel/trial-scratch"
    with pytest.raises(IsolationError, match=message):
        scratch.verify(
            SelfEngine(source),
            host_path,
            "/trial-scratch",
            maximum,
            (separate_devices,),
            root,
            in_container=True,
            mountinfo=mountinfo,
        )


def test_scratch_shared_with_state_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Vfs:
        f_blocks, f_frsize = 1, 1

    monkeypatch.setattr(scratch.os, "statvfs", lambda path: Vfs())
    (tmp_path / "scratch").mkdir()
    (tmp_path / "identity").mkdir()
    with pytest.raises(IsolationError, match="share a filesystem"):
        scratch.verify(
            None,
            str(tmp_path / "scratch"),
            str(tmp_path / "scratch"),
            2**30,
            (tmp_path / "state", tmp_path / "identity"),
            "/var/lib/docker",
            in_container=False,
            mountinfo=LOOP.format(mp=tmp_path / "scratch"),
        )


def test_scratch_host_mode_requires_identical_paths(tmp_path: Path) -> None:
    with pytest.raises(IsolationError, match="must equal"):
        scratch.verify(
            None, "/a", "/b", 2**30, tmp_path, "/var/lib/docker", in_container=False, mountinfo=""
        )


def test_parse_mountinfo_unescapes() -> None:
    entries = scratch.parse_mountinfo("1 2 3:4 / /with\\040space rw - ext4 /dev/loop0 rw\nbad\n")
    assert entries[0].mount_point == "/with space"


# --- worker wiring ----------------------------------------------------------------------------


def test_worker_without_trials_constructs_nothing(tmp_path: Path) -> None:
    assert worker.start_trials(tmp_path, None) is None


def test_worker_recovers_trials_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = []

    class Recording:
        def __init__(
            self,
            root: Path,
            profile: object,
            protected: tuple = (),
            identity_directory: Path | None = None,
        ) -> None:
            order.append("init")

        def recover(self) -> None:
            order.append("recover")

    monkeypatch.setattr("bagel_mcp.sink.publish.trials.executor.Executor", Recording)
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "CAPTURE_OWNERSHIP_DIRECTORY", None)
    worker.start_trials(tmp_path, object(), tmp_path / "identity" / "identity.yaml")
    assert order == ["init", "recover"]
    assert settings.CAPTURE_OWNERSHIP_DIRECTORY == str(tmp_path / "capture-ownership")


def test_capture_ownership_directory_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish import capture_metadata

    monkeypatch.setattr(settings, "CAPTURE_OWNERSHIP_DIRECTORY", str(tmp_path / "owners"))
    assert capture_metadata.directory() == tmp_path / "owners"
    monkeypatch.setattr(settings, "CAPTURE_OWNERSHIP_DIRECTORY", None)
    assert capture_metadata.directory().name == "capture-ownership"


def test_application_activation_preempts_the_trial_first(tmp_path: Path) -> None:
    """An install or rollback never waits for a trial: the trial is stopped, then it proceeds."""
    from test.sink.publish.applications.test_application_agent import provision

    agent, channel, engine = provision(tmp_path)
    agent.before_activation = lambda: engine.commands.append(["PREEMPT"])
    agent.tick()
    order = [c[0] for c in engine.commands]
    assert "PREEMPT" in order
    assert order.index("PREEMPT") < order.index("create")
    assert [r["status"] for r in channel.reports][-1] == "healthy"


def test_worker_identity_argument_reaches_the_trial_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shipped worker mounts identity at /identity and passes --identity; the CN
    check and ownership must read that directory, not FLEET_IDENTITY_DIRECTORY."""
    import importlib
    from types import SimpleNamespace

    from bagel_mcp.settings import settings
    from bagel_mcp.sink.publish.trials.profile import TrialProfile
    from test.sink.publish.trials.test_trial_executor import _identity_with_cert, trials_config

    identity_module = importlib.import_module("bagel_mcp.sink.publish.identity")
    seen = []
    cert = _identity_with_cert(tmp_path, "acme/robot1", "acme", "robot1")

    def load(directory: Path) -> object:
        seen.append(Path(directory))
        return SimpleNamespace(
            tenant="acme", robot_id="robot1", installation_id="ins_1", cert_path=cert.cert_path
        )

    monkeypatch.setattr(identity_module, "load_identity", load)
    from bagel_mcp.sink.publish import capture_metadata

    monkeypatch.setattr(capture_metadata, "load_identity", load)
    monkeypatch.setattr(settings, "FLEET_IDENTITY_DIRECTORY", str(tmp_path / "wrong"))
    monkeypatch.setattr(settings, "CAPTURE_OWNERSHIP_DIRECTORY", str(tmp_path / "owners"))
    (tmp_path / "scratch").mkdir()
    profile = TrialProfile.from_config(trials_config(tmp_path))
    executor = worker.start_trials(
        tmp_path / "state", profile, tmp_path / "identity" / "identity.yaml"
    )
    assert executor._tenant() == "acme"
    assert executor._owner() == {
        "tenant_id": "acme",
        "robot_id": "robot1",
        "installation_id": "ins_1",
    }
    assert seen and set(seen) == {tmp_path / "identity"}


def test_short_writes_are_completed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bagel_mcp.sink.publish.trials import collect as module

    real_write = os.write
    calls = []

    def one_byte(fd: int, data: object) -> int:
        calls.append(1)
        return real_write(fd, bytes(data)[:1])

    out, dest = tmp_path / "out", tmp_path / "dest"
    out.mkdir()
    payload = b"0123456789" * 7
    (out / "f").write_bytes(payload)
    monkeypatch.setattr(module.os, "write", one_byte)
    result = collect(out, dest, LIMITS)
    assert (dest / "f").read_bytes() == payload
    assert result.files[0]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert result.files[0]["size_bytes"] == len(payload)
    assert len(calls) == len(payload)


def test_a_write_that_makes_no_progress_fails_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.sink.publish.trials import collect as module

    out = tmp_path / "out"
    out.mkdir()
    (out / "f").write_bytes(b"data")
    monkeypatch.setattr(module.os, "write", lambda fd, data: 0)
    with pytest.raises(OSError, match="Short write"):
        collect(out, tmp_path / "dest", LIMITS)


def test_directories_count_against_the_entry_limit(tmp_path: Path) -> None:
    out, dest = tmp_path / "out", tmp_path / "dest"
    out.mkdir()
    for n in range(25):
        (out / f"d{n:02}").mkdir()
    result = collect(out, dest, LIMITS)
    assert result.directories == LIMITS["output_files"]
    assert result.truncated
    # The walk stops once its entry budget is spent; the rest are never visited.
    assert result.visited_entries == LIMITS["output_files"]
    assert len([p for p in dest.iterdir() if p.is_dir()]) == LIMITS["output_files"]


def test_open_descriptors_are_bounded_by_depth_not_siblings(tmp_path: Path) -> None:
    """More sibling directories than the soft fd limit must still collect fully.

    The collector runs inside the application worker; exhausting descriptors there
    would also break installs and rollbacks.
    """
    from bagel_mcp.sink.publish.trials import collect as module

    resource = pytest.importorskip("resource")
    out, dest = tmp_path / "out", tmp_path / "dest"
    siblings = 400
    for i in range(siblings):
        (out / f"d{i:04d}").mkdir(parents=True)
        (out / f"d{i:04d}" / "f").write_bytes(b"x")
    limits = {"output_files": 2000, "output_file_bytes": 10, "output_total_bytes": 10_000}
    # Count only this thread's opens and closes: other tests' background threads
    # (timers, watchers, detached collections) may open files at the same time, so a
    # process-wide /dev/fd count is racy.
    me, held, peak = threading.get_ident(), set(), [0]
    real_open, real_close = module.os.open, module.os.close

    def tracked_open(*args: object, **kwargs: object) -> int:
        fd = real_open(*args, **kwargs)
        if threading.get_ident() == me:
            held.add(fd)
            peak[0] = max(peak[0], len(held))
        return fd

    def tracked_close(fd: int) -> None:
        if threading.get_ident() == me:
            held.discard(fd)
        real_close(fd)

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    low = len(os.listdir("/dev/fd")) + 64
    assert low < siblings
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module.os, "open", tracked_open)
        patch.setattr(module.os, "close", tracked_close)
        resource.setrlimit(resource.RLIMIT_NOFILE, (low, hard))
        try:
            result = collect(out, dest, limits)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert len(result.files) == siblings and result.directories == siblings
    assert not result.truncated and result.rejected_entries == 0
    assert not held  # every descriptor the collector opened was closed
    # Directories down the current path, plus one source file and one copy target.
    assert peak[0] <= module.MAX_DEPTH + 2  # bounded by depth, not by 400 siblings


MIB = 1024 * 1024


@pytest.mark.parametrize("output_files", [1, 10])
def test_discarded_copies_are_charged_to_the_work_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_files: int
) -> None:
    """Codex case: four oversized outputs must not each get a fresh byte budget."""
    from bagel_mcp.sink.publish.trials import collect as module

    out, dest = tmp_path / "out", tmp_path / "dest"
    out.mkdir()
    for n in range(4):
        (out / f"big{n}").write_bytes(b"x" * (3 * MIB))
    written: list[int] = []
    real = module._write_all
    monkeypatch.setattr(
        module, "_write_all", lambda fd, data: (written.append(len(data)), real(fd, data))
    )
    limits = {
        "output_files": output_files,
        "output_file_bytes": 4 * MIB,
        "output_total_bytes": 2 * MIB,
    }
    result = collect(out, dest, limits)
    assert sum(written) == result.written_bytes <= 2 * MIB
    assert result.files == [] and result.copied_bytes == 0 and result.truncated
    assert not any(dest.iterdir())


def test_refused_entries_spend_the_work_budget_too(tmp_path: Path) -> None:
    """A directory flooded with refused names is streamed and stops at the budget."""
    out, dest = tmp_path / "out", tmp_path / "dest"
    out.mkdir()
    for n in range(500):
        (out / f"bad name {n}").write_bytes(b"x")
    result = collect(out, dest, LIMITS)
    assert result.visited_entries == LIMITS["output_files"]
    assert result.rejected_entries == LIMITS["output_files"] and result.truncated


class _Ordered:
    """A scandir stand-in that yields the real entries in a chosen order."""

    def __init__(self, entries: object, reverse: bool) -> None:
        with entries:
            self.entries = sorted(entries, key=lambda e: e.name, reverse=reverse)

    def __enter__(self) -> _Ordered:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def __iter__(self):  # noqa: ANN204
        return iter(self.entries)


def _collect_in_order(
    monkeypatch: pytest.MonkeyPatch, out: Path, dest: Path, limits: dict, reverse: bool
) -> dict:
    from bagel_mcp.sink.publish.trials import collect as module

    real = module.os.scandir
    with monkeypatch.context() as patch:
        patch.setattr(module.os, "scandir", lambda fd: _Ordered(real(fd), reverse))
        return collect(out, dest, limits).manifest()


def test_manifest_is_the_same_whatever_the_scandir_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    for name in ("b.txt", "a.txt", "c.bin"):
        (out / name).write_text(name)
    (out / "sub" / "z.txt").write_text("z")
    forward = _collect_in_order(monkeypatch, out, tmp_path / "d1", LIMITS, reverse=False)
    backward = _collect_in_order(monkeypatch, out, tmp_path / "d2", LIMITS, reverse=True)
    assert forward == backward
    assert [f["path"] for f in forward["files"]] == ["a.txt", "b.txt", "c.bin", "sub/z.txt"]


def test_a_flooded_tree_is_still_marked_truncated_in_either_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    for n in range(25):
        (out / f"f{n:02}").write_text(str(n))
    for reverse, dest in ((False, "d1"), (True, "d2")):
        manifest = _collect_in_order(monkeypatch, out, tmp_path / dest, LIMITS, reverse)
        paths = [f["path"] for f in manifest["files"]]
        assert manifest["truncated"] is True
        assert len(paths) == LIMITS["output_files"] and paths == sorted(paths)
