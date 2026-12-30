"""A whole tuning study over the toy simulator, run in this process (no container engine).

The real-engine twin, ``test_nav_toy_engine.py``, runs the same study through the images
and the isolation; this one keeps the loop, the ledger and the scores honest on every PR.
"""

import json
from pathlib import Path

from bagel_mcp.nav import __main__ as nav_cli
from test.nav import toy

IMAGES = (
    "--profile", "unused",
    "--driver-image", "d@sha256:" + "a" * 64,
    "--sut-image", "s@sha256:" + "b" * 64,
)  # fmt: skip


def tune(study: Path, tmp_path: Path, *extra: str) -> int:
    from scripts import stage_nav_sim

    driver, _ = stage_nav_sim.stage("toy", tmp_path / "stage")
    args = toy.tune_args(study, driver, *IMAGES, *extra)
    return nav_cli.main(
        args, make_factory=lambda _args, _space, _declared: lambda root: toy.ToyRunner(root)
    )


def test_a_study_finds_the_known_best_lookahead(tmp_path: Path) -> None:
    best, values = toy.expected_best(tmp_path / "expected")
    assert best == toy.BEST_LOOKAHEAD, values
    assert tune(tmp_path / "study", tmp_path) == 0
    attempts = toy.check_study(tmp_path / "study")
    assert len({a["execution_id"] for a in attempts}) == toy.TRIALS


def test_the_toy_study_resumes_without_repeating_a_trial(tmp_path: Path) -> None:
    study = tmp_path / "study"
    assert tune(study, tmp_path) == 0
    first = (study / "attempts.jsonl").read_text()
    assert tune(study, tmp_path) == 0
    assert (study / "attempts.jsonl").read_text() == first


def test_the_catalogue_check_refuses_a_space_the_images_do_not_offer(tmp_path: Path) -> None:
    from scripts import stage_nav_sim

    driver, _ = stage_nav_sim.stage("toy", tmp_path / "stage")
    knobs = json.loads((driver / "nav-knobs.json").read_text())
    knobs["lookahead"]["paths"] = ["controller.other"]
    (driver / "nav-knobs.json").write_text(json.dumps(knobs))
    args = toy.tune_args(tmp_path / "study", driver, *IMAGES)
    code = nav_cli.main(
        args, make_factory=lambda _args, _space, _declared: lambda root: toy.ToyRunner(root)
    )
    assert code == 2
