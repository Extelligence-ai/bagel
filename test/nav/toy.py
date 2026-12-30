"""Helpers for tests that run the toy simulator: in this process, or staged like its images."""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

from bagel_mcp.nav import objective as nav_objective
from bagel_mcp.nav import scenarios as nav_scenarios
from bagel_mcp.nav import scores as nav_scores
from bagel_mcp.nav import yamlpath
from bagel_mcp.nav.runner import NavScorer
from bagel_mcp.nav.trial import TrialResult

SIM = Path(__file__).resolve().parents[2] / "docker" / "nav-sim"
TOY = SIM / "toy"
KNOB_PATHS = {
    "max_vel_x": "controller.max_vel_x",
    "lookahead": "controller.lookahead",
    "correction_gain": "localizer.correction_gain",
}


def _load(name: str, path: Path) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


toy_sim = _load("toy_sim", TOY / "toy_sim.py")


def scenario_params(seed: int | None = None) -> dict:
    """Return the trial params of the toy sample's one scenario."""
    scenarios = nav_scenarios.load(TOY / "scenarios.yaml")
    params = scenarios.to_params(scenarios.scenarios[0], declared=("odom_drift",))
    if seed is not None:
        params["seed"] = seed
    return params


def run(directory: Path, knobs: dict | None = None, **scenario: object) -> Path:
    """Run the toy in this process with ``knobs`` over the baseline; return the recording."""
    params = scenario_params() | scenario
    baseline = yaml.safe_load((TOY / "baseline.yaml").read_text())
    patched = yamlpath.patch(baseline, {KNOB_PATHS[k]: float(v) for k, v in (knobs or {}).items()})
    directory.mkdir(parents=True, exist_ok=True)
    params_file = directory / "params.yaml"
    params_file.write_text(yaml.safe_dump(patched))
    out = directory / "recording.mcap"
    toy_sim.record(
        str(params_file),
        params["route"],
        params["seed"],
        params["time_limit"],
        params["goal_tolerance"],
        str(out),
        params.get("odom_drift"),
    )
    return out


def flat_scores(recording: Path) -> dict[str, float]:
    """Return the available scores of a recording, as the runner's scorer does."""
    report = nav_scores.score(recording, nav_scores.NavConfig())
    return {
        name: entry["value"]
        for name, entry in report["scores"].items()
        if isinstance(entry["value"], int | float)
    }


def objective() -> nav_objective.Objective:
    """Return the toy sample's objective."""
    return nav_objective.load(TOY / "objective.yaml")


# -- a study over the toy ----------------------------------------------------------------

EXPECTED = json.loads((Path(__file__).parent / "fixtures" / "toy_expected.json").read_text())
GRID = tuple(round(0.2 + 0.4 * i, 1) for i in range(6))
BEST_LOOKAHEAD = 0.6
FINALISTS, REPEATS = 1, 1
TRIALS = 1 + len(GRID) + (1 + FINALISTS) * REPEATS  # baseline, the grid, baseline + finalist


def tune_args(study: Path, driver_folder: Path, *extra: str) -> list[str]:
    """Return the ``tune`` command line for the toy sample (images and profile not included)."""
    return [
        "tune",
        "--study", str(study),
        "--space", str(TOY / "space.yaml"),
        "--objective", str(TOY / "objective.yaml"),
        "--scenarios", str(TOY / "scenarios.yaml"),
        "--catalogue", str(driver_folder),
        "--finalists", str(FINALISTS),
        "--repeats", str(REPEATS),
        "--no-holdout",
        *extra,
    ]  # fmt: skip


def expected_best(directory: Path) -> tuple[float, dict]:
    """Return the grid's best lookahead and every value, from runs in this process."""
    evaluate = objective().evaluate
    values = {}
    for lookahead in GRID:
        scores = flat_scores(run(directory / f"grid-{lookahead}", {"lookahead": lookahead}))
        evaluation = evaluate(scores)
        values[lookahead] = evaluation.value if evaluation.feasible else float("inf")
    return min(values, key=values.get), values


def check_study(study: Path) -> list[dict]:
    """Assert a finished toy study found the known best lookahead; return its attempts."""
    state = json.loads((study / "study.json").read_text())
    assert state["status"] == "done", state
    attempts = [json.loads(line) for line in (study / "attempts.jsonl").read_text().splitlines()]
    assert len(attempts) == TRIALS
    assert {a["status"] for a in attempts} == {"scored"}, [
        (a["candidate_id"], a["status"], a["reason"]) for a in attempts
    ]
    explored = {a["knobs"]["lookahead"]: a for a in attempts if a["phase"] == "explore"}
    assert tuple(sorted(explored)) == GRID
    winner = min(explored.values(), key=lambda a: a["objective"]["value"])
    assert winner["knobs"] == {"lookahead": BEST_LOOKAHEAD}
    assert state["decision"]["best"] == winner["candidate_id"]
    assert not state["decision"]["accepted"]  # no holdout: nothing is accepted
    # The runs produced the scores committed for the toy, whatever machine they ran on.
    baseline = next(a for a in attempts if a["phase"] == "baseline")
    for name, attempt in (("baseline", baseline), ("lookahead_0.6", winner)):
        for score, want in EXPECTED[name].items():
            got = attempt["scores"][score]
            assert got == pytest.approx(want, rel=0.02, abs=0.01), (name, score)
    return attempts


class ToyRunner:
    """A ``TrialRunner`` that runs the toy in this process, scored as the runner scores it."""

    declared_params = ("odom_drift",)

    def __init__(self, root: Path) -> None:
        """Keep recordings under ``root``."""
        self.root, self.count = Path(root), 0

    def describe(self) -> dict:
        """Say what this runner is."""
        return {"driver_image": "in-process", "limits": {"wall_seconds": 1}}

    def run(self, candidate: object, params: dict) -> TrialResult:
        """Run one trial."""
        self.count += 1
        folder = self.root / f"trial-{self.count:03d}"
        scenario = {k: params[k] for k in ("route", "seed", "time_limit", "goal_tolerance")}
        recording = run(folder, candidate.knobs, **scenario)
        sha = hashlib.sha256((TOY / "baseline.yaml").read_bytes()).hexdigest()
        (folder / "result.json").write_text(json.dumps({"baseline_sha256": sha}))
        scorer = NavScorer()
        flat = scorer.score(folder, {})
        return TrialResult(
            "ok",
            scores=flat,
            score_status={n: s for n, s in scorer.last["status"].items() if s != "ok"},
            exit_class="ok",
            execution_id=f"exe_{self.count:032x}",
            run_id=f"local:{self.count:032x}",
            recording=recording,
            recording_sha256=scorer.last["sha256"],
            baseline_sha256=sha,
        )
