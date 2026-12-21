"""The navigation tuning runbook: its offline commands run, its links resolve, its words are ours.

A fenced block marked ``sh offline`` needs no Docker, no root and no simulator: it is run
here, from a scratch folder with the committed fixtures linked in, so the runbook cannot
drift from the commands.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = ROOT / "doc" / "runbooks" / "navigation_tuning.md"
TEXT = RUNBOOK.read_text(encoding="utf-8")
OFFLINE = re.findall(r"^```sh offline\n(.*?)^```", TEXT, re.S | re.M)


def test_the_runbook_has_offline_commands() -> None:
    assert len(OFFLINE) >= 3


@pytest.mark.parametrize("block", OFFLINE, ids=[b.splitlines()[-1][:60] for b in OFFLINE])
def test_every_offline_command_block_runs(block: str, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (bin_dir / "python").chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    for name in ("test", "examples"):
        (work / name).symlink_to(ROOT / name)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
    }
    done = subprocess.run(  # noqa: S603
        ["/bin/sh", "-ec", block],
        check=False,
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr


def test_every_relative_link_resolves() -> None:
    for target in re.findall(r"\]\((\.[^)#]*)", TEXT):
        assert (RUNBOOK.parent / target).exists(), target


def test_the_internal_anchors_exist() -> None:
    headings = {
        re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-")
        for h in re.findall(r"^#+ (.*)$", TEXT, re.M)
    }
    for anchor in re.findall(r"\]\(#([^)]+)\)", TEXT):
        assert anchor in headings, anchor


def test_the_runbook_is_about_navigation_only() -> None:
    lowered = TEXT.lower()
    for word in ("fleet", "broker", "enroll", "delivery", "onyx"):
        assert word not in lowered, word


def test_the_runbook_says_the_things_the_sample_review_asked_for() -> None:
    for must in (
        "The simulator runs under `runc`",  # every architecture; the driver stays under runsc
        "does not run them",  # the root steps
        "0.25 m",  # goal tolerance against the scorer
        "before AMCL has published its first `map` to `odom`",  # loc_error degraded
        "--use-sim-time",
        "same OS user",
        "Not run",
    ):
        assert must in TEXT, must
