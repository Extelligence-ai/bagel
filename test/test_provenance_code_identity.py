"""Code identity: git with a timeout and no optional locks; failures are unknown, never clean."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bagel_mcp.provenance import code_identity

BUILD = {"build_id": "build-1", "vcs_ref": "a" * 40}


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    env = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(root)], check=True)  # noqa: S603, S607
    (root / "bagel_mcp").mkdir()
    (root / "bagel_mcp" / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(root), "add", "bagel_mcp/a.py"], check=True)  # noqa: S603, S607
    subprocess.run(["git", "-C", str(root), *env, "commit", "-qm", "init"], check=True)  # noqa: S603, S607
    return root


def test_clean_checkout_is_known_clean(tmp_path: Path) -> None:
    code = code_identity.current(build=None, root=_repo(tmp_path))
    assert code.identity["vcs_ref"] and code.identity["dirty"] is False
    assert code.identity["dirty_digest"] is None and code.known_clean


def test_dirty_digest_covers_tracked_edits_and_untracked_files(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "bagel_mcp" / "new.py").write_text("y = 2\n")  # untracked only: git diff HEAD misses it
    first = code_identity.current(build=None, root=root).identity
    assert first["dirty"] is True and first["dirty_digest"]
    (root / "bagel_mcp" / "new.py").write_text("y = 3\n")
    second = code_identity.current(build=None, root=root).identity
    assert second["dirty_digest"] != first["dirty_digest"]
    (root / "bagel_mcp" / "a.py").write_text("x = 2\n")
    third = code_identity.current(build=None, root=root).identity
    assert third["dirty_digest"] not in (first["dirty_digest"], second["dirty_digest"])
    assert not code_identity.CodeIdentity(third).known_clean


def test_git_runs_with_a_short_timeout_and_no_optional_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    calls = []
    real = subprocess.run

    def spy(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(code_identity.subprocess, "run", spy)
    code_identity.current(build=None, root=root)
    assert calls and all(c["timeout"] <= 2.0 for c in calls)
    assert all(c["env"]["GIT_OPTIONAL_LOCKS"] == "0" for c in calls)


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired(cmd="git", timeout=2.0),
        FileNotFoundError("git"),
        "nonzero",
    ],
)
def test_git_timeout_or_failure_is_unknown_never_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: object
) -> None:
    root = _repo(tmp_path)

    def broken(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        if failure == "nonzero":
            return subprocess.CompletedProcess(["git"], 128, b"", b"fatal")
        raise failure

    monkeypatch.setattr(code_identity.subprocess, "run", broken)
    identity = code_identity.current(build=None, root=root).identity
    assert identity["vcs_ref"] is None and identity["dirty"] is None
    assert not code_identity.CodeIdentity(identity).known_clean


def test_an_image_build_is_clean_and_pins_no_libs() -> None:
    code = code_identity.current(build=BUILD, root=None)
    assert code.identity["vcs_ref"] == BUILD["vcs_ref"] and code.identity["dirty"] is False
    assert code.identity["libs"] is None and "pyarrow" in code.detail["libs"]
    assert code.known_clean


def test_without_a_build_or_checkout_code_is_unknown_and_libs_are_identity() -> None:
    code = code_identity.current(build=None, root=None)
    assert code.identity["dirty"] is None and not code.known_clean
    assert "pyarrow" in code.identity["libs"] and "duckdb" in code.identity["libs"]


def test_two_builds_of_one_commit_have_different_identities() -> None:
    first = code_identity.current(build=BUILD, root=None).identity
    second = code_identity.current(build={**BUILD, "build_id": "build-2"}, root=None).identity
    assert first["build_id"] == "build-1" and first != second


def test_a_checkout_head_wins_over_build_metadata(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    head = code_identity.git(root, "rev-parse", "HEAD").decode().strip()
    code = code_identity.current(build={"build_id": "b", "vcs_ref": "f" * 40}, root=root)
    assert code.identity["vcs_ref"] == head != "f" * 40


def test_files_outside_the_package_do_not_make_it_dirty(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "notes.md").write_text("scratch")
    (root / "big.mcap").write_bytes(b"x" * 10)
    assert code_identity.current(build=None, root=root).identity["dirty"] is False


def test_untracked_files_are_streamed_and_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    (root / "bagel_mcp" / "huge.mcap").write_bytes(b"x" * 2048)
    monkeypatch.setattr(code_identity, "UNTRACKED_FILE_CAP", 1024)
    monkeypatch.setattr(Path, "read_bytes", lambda *_: pytest.fail("read wholly into memory"))
    identity = code_identity.current(build=None, root=root).identity
    assert identity["dirty"] is True and identity["dirty_digest"] == "untracked_too_large"
    assert not code_identity.CodeIdentity(identity).known_clean


def test_the_untracked_total_is_capped_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    for n in range(3):
        (root / "bagel_mcp" / f"f{n}.bin").write_bytes(b"x" * 600)
    monkeypatch.setattr(code_identity, "UNTRACKED_TOTAL_CAP", 1000)
    identity = code_identity.current(build=None, root=root).identity
    assert identity["dirty_digest"] == "untracked_too_large"


def test_an_unreadable_head_keeps_the_build_ref_but_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    monkeypatch.setattr(code_identity, "git", lambda *_args: None)  # dubious ownership
    identity = code_identity.current(build=BUILD, root=root).identity
    assert identity["vcs_ref"] == BUILD["vcs_ref"] and identity["dirty"] is None
    assert not code_identity.CodeIdentity(identity).known_clean


@pytest.mark.parametrize("where", ["current", "build"])
def test_safe_current_degrades_to_unknown_when_anything_raises(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    def boom(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("provenance unavailable")

    if where == "current":
        monkeypatch.setattr(code_identity, "current", boom)
        code = code_identity.safe_current(BUILD)
    else:
        code = code_identity.safe_current(boom)
    assert code.identity["vcs_ref"] is None and code.identity["dirty"] is None
    assert not code.known_clean


# -- CPU architecture and output libraries ----------------------------------------------------


@pytest.mark.parametrize("build", [BUILD, None])
def test_the_machine_is_always_identity_and_detail(
    build: dict | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_identity.platform, "machine", lambda: "aarch64")
    code = code_identity.current(build=build, root=None)
    assert code.identity["machine"] == "aarch64"
    assert code.detail["machine"] == "aarch64"


def test_a_checkout_records_the_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_identity.platform, "machine", lambda: "x86_64")
    code = code_identity.current(build=None, root=_repo(tmp_path))
    assert code.identity["machine"] == code.detail["machine"] == "x86_64"


def test_an_unknown_identity_still_records_the_machine_and_libs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(code_identity.platform, "machine", lambda: "arm64")
    code = code_identity.unknown()
    assert code.identity["machine"] == code.detail["machine"] == "arm64"
    assert "numpy" in code.detail["libs"]


def test_x86_and_arm64_builds_of_one_image_have_different_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(code_identity.platform, "machine", lambda: "x86_64")
    x86 = code_identity.current(build=BUILD, root=None).identity
    monkeypatch.setattr(code_identity.platform, "machine", lambda: "aarch64")
    arm = code_identity.current(build=BUILD, root=None).identity
    assert x86 != arm and {k: v for k, v in x86.items() if k != "machine"} == {
        k: v for k, v in arm.items() if k != "machine"
    }


def test_numpy_and_opencv_shape_outputs() -> None:
    assert {"numpy", "opencv-python-headless"} <= set(code_identity.OUTPUT_LIBS)
    libs = code_identity.output_libs()
    assert "numpy" in libs  # a hard dependency
    # Without a build id they are identity; with one, detail only.
    assert "numpy" in code_identity.current(build=None, root=None).identity["libs"]
    image = code_identity.current(build=BUILD, root=None)
    assert image.identity["libs"] is None and "numpy" in image.detail["libs"]


@pytest.mark.parametrize("build", [BUILD, None])
def test_the_system_is_always_identity_and_detail(
    build: dict | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_identity.platform, "system", lambda: "Darwin")
    code = code_identity.current(build=build, root=None)
    assert code.identity["system"] == code.detail["system"] == "Darwin"


def test_an_unknown_identity_still_records_the_system(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_identity.platform, "system", lambda: "Linux")
    code = code_identity.unknown()
    assert code.identity["system"] == code.detail["system"] == "Linux"


def test_machine_names_are_not_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS arm64 and Linux aarch64 give different outputs: two platforms, two identities."""
    monkeypatch.setattr(code_identity.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(code_identity.platform, "machine", lambda: "arm64")
    mac = code_identity.current(build=BUILD, root=None)
    monkeypatch.setattr(code_identity.platform, "system", lambda: "Linux")
    monkeypatch.setattr(code_identity.platform, "machine", lambda: "aarch64")
    linux = code_identity.current(build=BUILD, root=None)
    assert (mac.identity["system"], mac.identity["machine"]) == ("Darwin", "arm64")
    assert (linux.identity["system"], linux.identity["machine"]) == ("Linux", "aarch64")
    assert mac.identity != linux.identity
