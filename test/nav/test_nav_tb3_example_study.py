"""An example study over the TurtleBot3 sample, run for real (opt in, nightly workflow only).

``BAGEL_NAV_EXAMPLE`` names a folder under ``examples/nav_tuning`` (for instance
``timid_start``); the ``nav-sim`` workflow sets it from its ``example`` input and runs this
file as root, with ``runsc``, a disposable registry and the loop-mounted scratch, exactly as
``test_nav_tb3_engine.py`` does. The sample's images are built with the folder's baseline,
a held-out set is drawn on the map, and the study runs with the loop's defaults for its
size: random search over the folder's space (12 candidates), 3 finalists, 5 repeats, held-out
validation. Its report, ledger, best parameters and the baseline's and best candidate's
numbers are copied to ``$BAGEL_NAV_SIM_OUT/example/<name>`` for the runbook.

The test asserts only that the study ran to the end. Whether the loop found anything is the
result, not a pass condition.
"""

import json
import os
import platform
import shutil
from pathlib import Path

import pytest

from bagel_mcp.nav import __main__ as nav_cli
from bagel_mcp.nav import setup_sample

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = os.environ.get("BAGEL_NAV_EXAMPLE")
REGISTRY = os.environ.get("BAGEL_TEST_REGISTRY")
SCRATCH = os.environ.get("BAGEL_TEST_SCRATCH")
OUT = Path(os.environ.get("BAGEL_NAV_SIM_OUT", "nav-sim-out")) / "example" / (EXAMPLE or "")
pytestmark = [
    pytest.mark.skipif(
        os.environ.get("BAGEL_TEST_NAV_TB3") != "1" or not (EXAMPLE and REGISTRY and SCRATCH),
        reason="an example study runs in the nightly nav-sim workflow, on request",
    ),
    pytest.mark.timeout(9000),
]
NAV_CONFIG = {"robot_radius": 0.22}
MAX_CANDIDATES, FINALISTS, REPEATS = 12, 3, 5


def test_the_example_study_runs(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    from bagel_mcp.sink.publish.trials.executor import SCRATCH_OWNER_FILE

    (Path(SCRATCH) / SCRATCH_OWNER_FILE).unlink(missing_ok=True)
    folder = ROOT / "examples" / "nav_tuning" / EXAMPLE
    work = tmp_path / "tb3"
    prepared = setup_sample.setup("tb3", work, registry=REGISTRY, scratch=SCRATCH, study=folder)
    (work / "nav_config.yaml").write_text(json.dumps(NAV_CONFIG))
    OUT.mkdir(parents=True, exist_ok=True)
    study = work / "study"
    code = nav_cli.main(
        [
            "tune",
            "--study", str(study),
            "--space", str(work / "space.yaml"),
            "--objective", str(work / "objective.yaml"),
            "--scenarios", str(work / "scenarios.dev.yaml"),
            "--profile", str(work / "profile.json"),
            "--driver-image", prepared.images["driver"],
            "--sut-image", prepared.images["sut"],
            "--catalogue", str(prepared.catalogue),
            "--nav-config", str(work / "nav_config.yaml"),
            "--max-candidates", str(MAX_CANDIDATES),
            "--finalists", str(FINALISTS),
            "--repeats", str(REPEATS),
            "--holdout", prepared.holdout_set,
        ]
    )  # fmt: skip
    output = capsys.readouterr()
    print(output.out, output.err)  # noqa: T201
    for name in ("report.md", "attempts.jsonl", "study.json", "best_params.yaml", "best.diff"):
        if (study / name).exists():
            shutil.copy2(study / name, OUT / name)
    (OUT / "run.json").write_text(
        json.dumps(
            {
                "example": EXAMPLE,
                "architecture": platform.machine(),
                "simulator_runtime": "runc" if prepared.operator_simulator else "runsc",
                "max_candidates": MAX_CANDIDATES,
                "finalists": FINALISTS,
                "repeats": REPEATS,
            },
            indent=2,
        )
    )
    assert code == 0, output.err
    assert json.loads((study / "study.json").read_text())["status"] == "done"
