"""A tuning study over the toy simulator, through the real isolation (gVisor ``runsc``).

Opt in with BAGEL_TEST_TRIAL_ENGINE=1. The CI ``trial-isolation`` job runs this on amd64
and arm64 runners as root, with ``runsc`` installed, a disposable local registry
(BAGEL_TEST_REGISTRY) and a loop-mounted ext4 scratch image (BAGEL_TEST_SCRATCH); it sets
BAGEL_REQUIRE_NO_SKIPS=1, so a skip fails it.

The driver and the toy simulator images are built here from the staged sample, pushed to
the registry, and pulled back by digest, as a user's study does.

Only uniquely labelled test containers, networks and images are removed.
"""

import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from bagel_mcp.nav import __main__ as nav_cli
from bagel_mcp.sink.publish.trials import isolation
from bagel_mcp.sink.publish.trials.engine import Engine
from scripts import stage_nav_sim
from test.nav import toy

REGISTRY = os.environ.get("BAGEL_TEST_REGISTRY")
SCRATCH = os.environ.get("BAGEL_TEST_SCRATCH")
pytestmark = pytest.mark.skipif(
    os.environ.get("BAGEL_TEST_TRIAL_ENGINE") != "1" or not REGISTRY or not SCRATCH,
    reason="the toy simulator study runs in the trial-isolation CI job",
)

LIMITS = {
    "wall_seconds": 300,
    "memory_bytes": 512 * 2**20,
    "cpus": 1,
    "pids": 256,
    "tmpfs_bytes": 64 * 2**20,
    "output_files": 16,
    "output_file_bytes": 32 * 2**20,
    "output_total_bytes": 64 * 2**20,
}


def docker(*args: str) -> bytes:
    return subprocess.run(["docker", *args], check=True, capture_output=True).stdout  # noqa: S603, S607


def push(context: Path, tag: str) -> str:
    docker("build", "-q", "-t", tag, str(context))
    docker("push", "-q", tag)
    inspected = json.loads(docker("image", "inspect", tag))[0]
    assert not inspected["Config"].get("Volumes"), "an image that declares a VOLUME is refused"
    ref = next(r for r in inspected["RepoDigests"] if r.startswith(tag.rsplit(":", 1)[0] + "@"))
    # The executor must pull by digest: drop this test's own references only, never the image
    # id, so other tags of the same content on a shared daemon survive.
    docker("image", "rm", tag)
    subprocess.run(["docker", "image", "rm", ref], check=False, capture_output=True)  # noqa: S603, S607
    return ref


@pytest.fixture(scope="module")
def images(tmp_path_factory: pytest.TempPathFactory) -> dict:
    prefix = f"{REGISTRY}/bagel-nav-{uuid.uuid4().hex[:10]}"
    driver, sut = stage_nav_sim.stage("toy", tmp_path_factory.mktemp("stage"))
    return {
        "prefix": prefix + "/",
        "catalogue": driver,
        "driver": push(driver, f"{prefix}/sim-drivers/bagel-nav-driver:1"),
        "sut": push(sut, f"{prefix}/bagel-nav-toy-sut:1"),
    }


def write_profile(images: dict, tmp_path: Path) -> Path:
    capture = tmp_path / "capture"
    capture.mkdir()
    profile = {
        "trials": {
            "enabled": True,
            "capture_installed": False,
            "driver_registry_prefixes": [images["prefix"] + "sim-drivers/"],
            "software_registry_prefixes": [images["prefix"]],
            "runtimes": {"sut": "runsc", "driver": "runsc"},
            "scratch_host_path": SCRATCH,
            "scratch_mount": SCRATCH,
            "scratch_max_bytes": 512 * 2**20,
            "capture_state_directory": str(capture),
            "limits_ceiling": {**LIMITS, "offline_grace_seconds": 300},
        }
    }
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile))
    return path


def test_a_toy_study_finds_the_known_best_lookahead_under_runsc(
    images: dict, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from bagel_mcp.sink.publish.trials.executor import SCRATCH_OWNER_FILE

    # Isolation tests earlier in the job claimed the shared scratch mount and have
    # finished: release that test-only claim, as an operator would.
    (Path(SCRATCH) / SCRATCH_OWNER_FILE).unlink(missing_ok=True)
    best, values = toy.expected_best(tmp_path / "expected")
    assert best == toy.BEST_LOOKAHEAD, values

    study = tmp_path / "study"
    code = nav_cli.main(
        toy.tune_args(
            study,
            images["catalogue"],
            "--profile", str(write_profile(images, tmp_path)),
            "--driver-image", images["driver"],
            "--sut-image", images["sut"],
            "--trial-wall-seconds", "240",
        )
    )  # fmt: skip
    output = capsys.readouterr()
    print(output.out, output.err)  # noqa: T201
    assert code == 0, output.err
    attempts = toy.check_study(study)

    # One ledger line and one runner record per trial, joined by execution id, and the
    # records say the isolation was the strict one.
    records = {
        p.stem: json.loads(p.read_text()) for p in (study / "runner" / "records").glob("*.json")
    }
    assert {a["execution_id"] for a in attempts} == set(records)
    for record in records.values():
        assert record["provenance"]["runtimes"] == {"sut": "runsc", "driver": "runsc"}

    assert not Engine().labelled("container", isolation.LABEL)
    assert not Engine().labelled("network", isolation.LABEL)
