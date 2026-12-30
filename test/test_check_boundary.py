"""scripts/check_boundary.sh must fail closed (PR #326 review).

`git grep` exits 1 for "no matches" but 2+ for errors. Treating every non-zero
exit as a clean scan let the lint gate pass when the scan never ran.
"""

import pathlib
import shutil
import subprocess

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "check_boundary.sh"


def _run(root: pathlib.Path) -> subprocess.CompletedProcess:
    (root / "scripts").mkdir()
    shutil.copy(SCRIPT, root / "scripts" / "check_boundary.sh")
    return subprocess.run(  # noqa: S603 -- the repo's own script, copied by this test
        ["bash", str(root / "scripts" / "check_boundary.sh")],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "GIT_CEILING_DIRECTORIES": str(root.parent)},
    )


def _git(root: pathlib.Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 -- git on a directory this test created
        ["git", "-C", str(root), *args],  # noqa: S607
        check=True,
        capture_output=True,
    )


def test_git_grep_error_fails_the_check(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "not-a-repo"
    root.mkdir()
    result = _run(root)
    assert result.returncode not in (0, 1), result
    assert "boundary check passed" not in result.stdout
    assert "could not run" in result.stderr


def test_clean_repo_passes(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "README.md").write_text("generic fleet service\n")
    _git(root, "add", "README.md")
    result = _run(root)
    assert result.returncode == 0, result
    assert "boundary check passed" in result.stdout


def test_vendor_name_fails(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    vendor = bytes([0o155, 0o141, 0o164, 0o143, 0o150, 0o141]).decode()
    (root / "README.md").write_text(f"talks to {vendor.title()}\n")
    _git(root, "add", "README.md")
    result = _run(root)
    assert result.returncode == 1, result
    assert "Boundary rule violated" in result.stderr
