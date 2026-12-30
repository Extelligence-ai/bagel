"""The ``python -m bagel_mcp.nav`` commands."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from bagel_mcp.nav import __main__ as cli
from bagel_mcp.nav import holdout as nav_holdout
from test.nav import fakes
from test.nav.test_nav_study import BASELINE_YAML, DEV, SPACE, formula

FLAGS = (
    "--study", "--space", "--objective", "--scenarios", "--profile", "--driver-image",
    "--sut-image", "--nav-config", "--catalogue", "--strategy", "--seed", "--max-candidates",
    "--max-wall-minutes", "--finalists", "--repeats", "--min-gain", "--patience",
    "--keep-recordings", "--holdout", "--no-holdout", "--trial-wall-seconds",
)  # fmt: skip
IMAGE = "registry.example.com/x/y@sha256:" + "a" * 64


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(nav_holdout.STORE_ENV, str(tmp_path / "store"))
    (tmp_path / "baseline.yaml").write_text(BASELINE_YAML)
    (tmp_path / "space.yaml").write_text(yaml.safe_dump(SPACE, sort_keys=False))
    (tmp_path / "scenarios.dev.yaml").write_text(yaml.safe_dump(DEV, sort_keys=False))
    objective = fakes.objective().model_dump(mode="json", by_alias=True, exclude_defaults=False)
    (tmp_path / "objective.yaml").write_text(yaml.safe_dump(objective, sort_keys=False))
    (tmp_path / "profile.json").write_text("{}")
    return tmp_path


def tune_args(root: Path, *more: str) -> list[str]:
    return [
        "tune", "--study", str(root / "study"), "--space", str(root / "space.yaml"),
        "--objective", str(root / "objective.yaml"),
        "--scenarios", str(root / "scenarios.dev.yaml"),
        "--profile", str(root / "profile.json"), "--driver-image", IMAGE, "--sut-image", IMAGE,
        "--repeats", "2", "--finalists", "2", *more,
    ]  # fmt: skip


def fake_factory(args: object, space: object, declared: object) -> object:
    runner = fakes.FormulaRunner(formula)
    return lambda root: runner


def test_tune_help_documents_every_flag() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "bagel_mcp.nav", "tune", "--help"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    for flag in FLAGS:
        assert flag in result.stdout, flag
    assert nav_holdout.STORE_ENV not in result.stdout


def test_tune_runs_a_study_and_prints_the_decision(
    files: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = cli.main(tune_args(files, "--no-holdout"), make_factory=fake_factory)
    out = capsys.readouterr().out
    assert status == 0
    assert "kept: not validated on held-out scenarios" in out
    assert (files / "study" / "report.md").exists()
    assert json.loads((files / "study" / "study.json").read_text())["status"] == "done"
    assert (files / "baseline.yaml").read_text() == BASELINE_YAML


def test_tune_needs_a_holdout_decision(files: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(tune_args(files), make_factory=fake_factory)
    assert exit_info.value.code == 2
    assert "--holdout" in capsys.readouterr().err


def test_holdout_new_then_tune_accepts(files: Path, capsys: pytest.CaptureFixture[str]) -> None:
    status = cli.main(
        ["holdout", "new", "--world", "w", "--count", "3",
         "--dev", str(files / "scenarios.dev.yaml"), "--bounds=-9,-9,9,9"],
        make_factory=fake_factory,
    )  # fmt: skip
    commitment = json.loads(capsys.readouterr().out)
    assert status == 0 and set(commitment) == {"set", "scenarios_sha256", "scenarios"}
    status = cli.main(tune_args(files, "--holdout", commitment["set"]), make_factory=fake_factory)
    assert status == 0
    assert "accepted" in capsys.readouterr().out
    assert (files / "study" / "best_params.yaml").exists()
    stored = json.loads((files / "study" / "holdout.commitment.json").read_text())
    assert stored == commitment


def test_holdout_new_needs_a_place_to_sample(
    files: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(
            [
                "holdout",
                "new",
                "--world",
                "w",
                "--count",
                "2",
                "--dev",
                str(files / "scenarios.dev.yaml"),
            ]
        )
    assert "--bounds" in capsys.readouterr().err


def test_a_stopped_study_exits_3_and_a_refused_one_exits_4(
    files: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bagel_mcp.nav.trial import TrialResult

    down = fakes.FormulaRunner(
        formula, outcome=lambda i, c, p: TrialResult("infrastructure", detail="down")
    )
    assert (
        cli.main(tune_args(files, "--no-holdout"), make_factory=lambda a, s, d: lambda r: down) == 3
    )
    assert "down" in capsys.readouterr().err
    quiet = fakes.FormulaRunner(
        formula,
        outcome=lambda i, c, p: TrialResult(
            "ok", scores={"goals_reached_fraction": 1.0}, exit_class="ok"
        ),
    )
    args = tune_args(files, "--no-holdout")
    args[2] = str(files / "study2")
    assert cli.main(args, make_factory=lambda a, s, d: lambda r: quiet) == 4
    assert "time_to_goal_s" in capsys.readouterr().err


def test_bad_input_exits_2_with_a_message(files: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (files / "space.yaml").write_text("schema: nope\n")
    assert cli.main(tune_args(files, "--no-holdout"), make_factory=fake_factory) == 2
    assert "error:" in capsys.readouterr().err


def test_show_prints_the_table(files: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(tune_args(files, "--no-holdout"), make_factory=fake_factory)
    capsys.readouterr()
    assert cli.main(["show", str(files / "study")]) == 0
    assert "c0000" in capsys.readouterr().out


def test_score_still_works() -> None:
    fixture = Path(__file__).parent / "fixtures" / "run_01.mcap"
    assert cli.main(["score", str(fixture)]) == 0
