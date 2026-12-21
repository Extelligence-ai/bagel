"""The tuning loop against a runner that maps knobs to scores by formula."""

import ast
import json
from pathlib import Path

import pytest
import yaml

from bagel_mcp.nav import holdout as nav_holdout
from bagel_mcp.nav import scenarios as nav_scenarios
from bagel_mcp.nav import space as nav_space
from bagel_mcp.nav import study as nav_study
from bagel_mcp.nav.trial import TrialResult
from test.nav import fakes

BASELINE_YAML = "# kept by hand\nctl:\n  speed: 5\n  gain: false\n  other: 1.5\n"
SPACE = {
    "schema": "bagel.nav.space.v1",
    "params_file": "baseline.yaml",
    "knobs": {
        "speed": {"path": "ctl.speed", "type": "int", "range": [1, 9]},
        "gain": {"path": "ctl.gain", "type": "bool"},
    },
}
DEV = {
    "schema": "bagel.nav.scenarios.v1",
    "world": "w",
    "scenarios": [
        {
            "id": f"dev-{i}",
            "start": [i, 0, 0],
            "goals": [[i + 5, 5, 0]],
            "seed": 10 * i,
            "time_limit": 100,
            "goal_tolerance": 0.25,
        }
        for i in (1, 2)
    ],
}


def formula(knobs: dict) -> float:
    """Best is speed 9, gain off: 10. The baseline (5, off) scores 50."""
    return 100.0 - 10.0 * knobs.get("speed", 5) + (30.0 if knobs.get("gain", False) else 0.0)


@pytest.fixture
def params_file(tmp_path: Path) -> Path:
    path = tmp_path / "baseline.yaml"
    path.write_text(BASELINE_YAML)
    return path


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(nav_holdout.STORE_ENV, str(tmp_path / "store"))
    return tmp_path / "store"


def make_study(  # noqa: PLR0913 -- test knobs
    tmp_path: Path,
    params_file: Path,
    runner: fakes.FormulaRunner | None = None,
    *,
    holdout_runner: fakes.FormulaRunner | None = None,
    commitment: dict | None = None,
    name: str = "study",
    **options: object,
) -> tuple[nav_study.Study, fakes.FormulaRunner]:
    runner = runner or fakes.FormulaRunner(formula)

    def factory(root: Path) -> fakes.FormulaRunner:
        return holdout_runner if holdout_runner and "runs" in root.parts else runner

    chosen = nav_holdout.Holdout(commitment) if commitment else None
    study = nav_study.Study(
        tmp_path / name,
        nav_space.parse(SPACE),
        fakes.objective(),
        nav_scenarios.parse(DEV),
        factory,
        params_file=params_file,
        options=nav_study.Options(**{"repeats": 2, "finalists": 2, **options}),
        holdout=chosen,
    )
    return study, runner


def holdout_set(scenarios: int = 3) -> dict:
    dev = nav_scenarios.parse(DEV)
    return nav_holdout.new_set("w", scenarios, dev, nav_holdout.FreeSpace.from_bounds(-9, -9, 9, 9))


def ledger(study_dir: Path) -> list[dict]:
    lines = (study_dir / "attempts.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_finds_the_known_optimum_and_accepts_it_on_the_holdout(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    study, _ = make_study(tmp_path, params_file, commitment=holdout_set())
    outcome = study.run()
    assert outcome.best_candidate is not None
    assert outcome.best_knobs == {"speed": 9, "gain": False}
    assert outcome.accepted is True
    assert outcome.decision.startswith("accepted")
    patched = yaml.safe_load((tmp_path / "study" / "best_params.yaml").read_text())
    assert patched == {"ctl": {"speed": 9, "gain": False, "other": 1.5}}
    diff = (tmp_path / "study" / "best.diff").read_text()
    assert "ctl.speed: 5 -> 9" in diff
    assert "gain" not in diff  # unchanged values are not listed
    assert params_file.read_text() == BASELINE_YAML  # the baseline is never written


def test_every_trial_has_exactly_one_ledger_line_joined_to_the_runner(
    tmp_path: Path, params_file: Path
) -> None:
    study, runner = make_study(tmp_path, params_file)
    study.run()
    lines = ledger(tmp_path / "study")
    assert [line["seq"] for line in lines] == list(range(len(lines)))
    assert len(lines) == len(runner.calls)
    assert [line["execution_id"] for line in lines] == [f"exe_{i:032x}" for i in range(len(lines))]
    assert {line["phase"] for line in lines} == {"baseline", "explore", "finalist"}
    keys = {(x["candidate_id"], x["scenario"], x["repeat"]) for x in lines}
    assert len(keys) == len(lines)
    first = lines[0]
    assert set(first) == {
        "schema", "seq", "phase", "candidate_id", "knobs", "scenario", "repeat", "seed",
        "execution_id", "run_id", "status", "reason", "exit_class", "scores", "score_status",
        "objective", "recording_sha256", "started_at", "finished_at",
    }  # fmt: skip
    assert first["schema"] == "bagel.nav.attempt.v1" and first["candidate_id"] == "c0000"
    assert first["knobs"] == {} and first["status"] == "scored"


def test_trials_receive_params_and_never_ids(tmp_path: Path, params_file: Path) -> None:
    study, runner = make_study(tmp_path, params_file)
    study.run()
    for _, params in runner.calls:
        assert set(params) == {"world", "route", "seed", "time_limit", "goal_tolerance"}
        assert "dev-" not in json.dumps(params)
    explore = {(c, p["seed"]) for c, p in runner.calls}
    assert len(explore) == len(runner.calls)  # repeats use new seeds, never the same twice


@pytest.mark.parametrize("stop_after", [1, 2, 7, 20, 41, 49])
def test_kill_and_resume_gives_the_same_answer_with_no_duplicate_trial(
    tmp_path: Path, params_file: Path, stop_after: int
) -> None:
    whole, _ = make_study(tmp_path, params_file, name="whole")
    expected = whole.run()
    interrupted, _ = make_study(
        tmp_path, params_file, fakes.FormulaRunner(formula, interrupt_after=stop_after), name="cut"
    )
    with pytest.raises(KeyboardInterrupt):
        interrupted.run()
    resumed, runner = make_study(tmp_path, params_file, name="cut")
    outcome = resumed.run()
    assert (outcome.best_candidate, outcome.decision) == (
        expected.best_candidate,
        expected.decision,
    )
    lines = ledger(tmp_path / "cut")
    keys = [(x["candidate_id"], x["scenario"], x["repeat"]) for x in lines]
    assert len(keys) == len(set(keys))
    assert {k for k in keys} == {
        (x["candidate_id"], x["scenario"], x["repeat"]) for x in ledger(tmp_path / "whole")
    }
    assert len(lines) == stop_after + len(runner.calls)


def test_a_torn_last_line_is_dropped_on_resume(tmp_path: Path, params_file: Path) -> None:
    cut, _ = make_study(
        tmp_path, params_file, fakes.FormulaRunner(formula, interrupt_after=5), name="cut"
    )
    with pytest.raises(KeyboardInterrupt):
        cut.run()
    path = tmp_path / "cut" / "attempts.jsonl"
    path.write_text(path.read_text() + '{"schema": "bagel.nav.att')
    resumed, _ = make_study(tmp_path, params_file, name="cut")
    resumed.run()
    assert all(isinstance(x, dict) for x in ledger(tmp_path / "cut"))


def test_a_changed_space_is_refused_on_resume(tmp_path: Path, params_file: Path) -> None:
    cut, _ = make_study(
        tmp_path, params_file, fakes.FormulaRunner(formula, interrupt_after=5), name="cut"
    )
    with pytest.raises(KeyboardInterrupt):
        cut.run()
    other = dict(SPACE, knobs={"speed": {**SPACE["knobs"]["speed"], "range": [1, 8]}})
    again = nav_study.Study(
        tmp_path / "cut", nav_space.parse(other), fakes.objective(), nav_scenarios.parse(DEV),
        lambda root: fakes.FormulaRunner(formula), params_file=params_file,
        options=nav_study.Options(repeats=2, finalists=2),
    )  # fmt: skip
    with pytest.raises(nav_study.StudyError, match="space"):
        again.run()


def lines_for(study_dir: Path, **match: object) -> list[dict]:
    return [x for x in ledger(study_dir) if all(x[k] == v for k, v in match.items())]


def test_ok_without_an_objective_score_is_unscored_and_infeasible(
    tmp_path: Path, params_file: Path
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.knobs.get("speed") == 9 and candidate.knobs.get("gain") is False:
            return TrialResult("ok", scores={"goals_reached_fraction": 1.0}, exit_class="ok")
        return None

    study, _ = make_study(tmp_path, params_file, fakes.FormulaRunner(formula, outcome=outcome))
    result = study.run()
    bad = [x for x in ledger(tmp_path / "study") if x["knobs"] == {"speed": 9, "gain": False}]
    assert bad and all(x["status"] == "unscored" and x["reason"] == "missing_score" for x in bad)
    assert all(x["objective"]["feasible"] is False and x["objective"]["value"] is None for x in bad)
    assert result.best_knobs != {"speed": 9, "gain": False}


def test_a_crashed_stack_counts_against_the_candidate(tmp_path: Path, params_file: Path) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.knobs.get("speed") == 9:
            return TrialResult("crashed", exit_class="sut_exited", detail="x")
        return None

    study, _ = make_study(tmp_path, params_file, fakes.FormulaRunner(formula, outcome=outcome))
    result = study.run()
    crashed = [x for x in ledger(tmp_path / "study") if x["reason"] == "sut_exited"]
    assert crashed and all(x["status"] == "unscored" for x in crashed)
    assert result.best_knobs["speed"] != 9
    # Once a candidate has crashed the rest of its scenarios are not worth running.
    c9 = {x["candidate_id"] for x in crashed}
    assert all(len(lines_for(tmp_path / "study", candidate_id=c, phase="explore")) == 1 for c in c9)


def test_an_infrastructure_failure_is_retried_once(tmp_path: Path, params_file: Path) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        return TrialResult("infrastructure", detail="engine hiccup") if i == 3 else None

    study, runner = make_study(tmp_path, params_file, fakes.FormulaRunner(formula, outcome=outcome))
    study.run()
    lines = ledger(tmp_path / "study")
    assert [x["reason"] for x in lines if x["status"] == "unscored"] == ["infrastructure"]
    flawed = next(x for x in lines if x["reason"] == "infrastructure")
    retry = lines[flawed["seq"] + 1]
    assert (retry["candidate_id"], retry["scenario"]) == (
        flawed["candidate_id"],
        flawed["scenario"],
    )
    assert retry["status"] == "scored"


def test_a_second_infrastructure_failure_stops_the_study_and_it_resumes(
    tmp_path: Path, params_file: Path
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        return TrialResult("infrastructure", detail="docker is down") if i in (3, 4) else None

    study, _ = make_study(tmp_path, params_file, fakes.FormulaRunner(formula, outcome=outcome))
    with pytest.raises(nav_study.StudyStopped, match="docker is down") as stopped:
        study.run()
    assert stopped.value.reason == "infrastructure"
    state = json.loads((tmp_path / "study" / "study.json").read_text())
    assert state["status"] == "stopped" and "docker is down" in state["reason"]
    resumed, runner = make_study(tmp_path, params_file)
    assert resumed.run().best_knobs == {"speed": 9, "gain": False}
    assert len(runner.calls) > 0


def test_a_baseline_hash_the_image_disagrees_with_stops_the_study(
    tmp_path: Path, params_file: Path
) -> None:
    runner = fakes.FormulaRunner(formula, baseline_sha256="00" * 32)
    study, _ = make_study(tmp_path, params_file, runner)
    with pytest.raises(nav_study.StudyStopped) as stopped:
        study.run()
    assert stopped.value.reason == "baseline_mismatch"
    last = ledger(tmp_path / "study")[-1]
    assert last["status"] == "unscored" and last["reason"] == "baseline_mismatch"


def test_a_baseline_that_cannot_produce_an_objective_score_refuses_to_start(
    tmp_path: Path, params_file: Path
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        return TrialResult("ok", scores={"goals_reached_fraction": 1.0}, exit_class="ok")

    study, runner = make_study(tmp_path, params_file, fakes.FormulaRunner(formula, outcome=outcome))
    with pytest.raises(nav_study.BaselineUnscoredError, match="time_to_goal_s"):
        study.run()
    assert {c for c, _ in runner.calls} == {"c0000"}


def test_the_candidate_budget_still_reaches_a_decision(tmp_path: Path, params_file: Path) -> None:
    study, _ = make_study(tmp_path, params_file, max_candidates=3, strategy="random")
    outcome = study.run()
    explored = {x["candidate_id"] for x in ledger(tmp_path / "study") if x["phase"] == "explore"}
    assert len(explored) == 3
    assert outcome.decision.startswith("kept")
    assert (tmp_path / "study" / "report.md").exists()


def test_the_wall_budget_stops_exploring_and_says_so(tmp_path: Path, params_file: Path) -> None:
    clock = iter(range(0, 10**6, 600))  # ten minutes pass at every look

    runner = fakes.FormulaRunner(formula)
    study = nav_study.Study(
        tmp_path / "study", nav_space.parse(SPACE), fakes.objective(), nav_scenarios.parse(DEV),
        lambda root: runner, params_file=params_file, clock=lambda: next(clock),
        options=nav_study.Options(repeats=2, finalists=2, max_wall_minutes=60),
    )  # fmt: skip
    outcome = study.run()
    explored = {x["candidate_id"] for x in ledger(tmp_path / "study") if x["phase"] == "explore"}
    assert 0 < len(explored) < 18
    assert any("wall" in note for note in outcome.notes)
    assert "wall" in (tmp_path / "study" / "report.md").read_text()
    assert {x["phase"] for x in ledger(tmp_path / "study")} == {"baseline", "explore", "finalist"}


def test_patience_stops_exploring_after_no_improvement(tmp_path: Path, params_file: Path) -> None:
    study, _ = make_study(tmp_path, params_file, patience=1)
    outcome = study.run()
    explored = {x["candidate_id"] for x in ledger(tmp_path / "study") if x["phase"] == "explore"}
    assert len(explored) < 18
    assert any("patience" in note for note in outcome.notes)


def test_a_gain_inside_the_holdout_noise_is_kept_not_accepted(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    noisy = fakes.FormulaRunner(formula, noise=3000)
    study, _ = make_study(tmp_path, params_file, holdout_runner=noisy, commitment=holdout_set())
    outcome = study.run()
    assert outcome.accepted is False
    assert outcome.decision == "kept: no reliable improvement"
    assert not (tmp_path / "study" / "best_params.yaml").exists()
    report = (tmp_path / "study" / "report.md").read_text()
    assert "kept: no reliable improvement" in report
    assert "speed" in report  # the best dev candidate is still listed, with its numbers


def test_the_report_says_in_words_when_the_baseline_had_no_value_on_held_out_routes(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.candidate_id == "c0000":
            return TrialResult("ok", scores={"goals_reached_fraction": 0.0}, exit_class="ok")
        return None

    runner = fakes.FormulaRunner(formula, outcome=outcome)
    study, _ = make_study(tmp_path, params_file, holdout_runner=runner, commitment=holdout_set())
    result = study.run()
    report = (tmp_path / "study" / "report.md").read_text()
    assert "None" not in report
    assert result.accepted is True
    assert "the baseline missed a requirement" in result.decision
    assert "baseline missed a requirement" in report


def test_without_a_holdout_nothing_is_ever_accepted(tmp_path: Path, params_file: Path) -> None:
    outcome = make_study(tmp_path, params_file)[0].run()
    assert outcome.accepted is False
    assert outcome.decision == "kept: not validated on held-out scenarios"
    assert outcome.best_knobs == {"speed": 9, "gain": False}
    assert not (tmp_path / "study" / "best_params.yaml").exists()


def test_when_the_baseline_stays_best_nothing_is_compared(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    flat = fakes.FormulaRunner(lambda knobs: 50.0)
    study, _ = make_study(tmp_path, params_file, flat, commitment=holdout_set())
    outcome = study.run()
    assert outcome.accepted is False and "baseline" in outcome.decision
    assert not (store / next(store.iterdir()).name / "evaluations.jsonl").exists()


def test_the_study_directory_holds_no_holdout_coordinate(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    commitment = holdout_set()
    holdout = nav_holdout.Holdout(commitment)
    make_study(tmp_path, params_file, commitment=commitment)[0].run()
    routes = [holdout.scenarios.to_params(s)["route"] for s in holdout.scenarios.scenarios]
    ids = [s.id for s in holdout.scenarios.scenarios]
    text = "\n".join(
        path.read_text(errors="replace")
        for path in (tmp_path / "study").rglob("*")
        if path.is_file()
    )
    assert not any(route in text for route in routes)
    assert not any(i in text for i in ids)
    assert json.loads((tmp_path / "study" / "holdout.commitment.json").read_text()) == commitment
    state = json.loads((tmp_path / "study" / "study.json").read_text())
    assert state["holdout"]["result"].keys() >= {"improved", "objective_baseline", "objective_best"}


def test_a_study_refuses_a_set_other_than_the_one_it_committed_to(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    first, second = holdout_set(), holdout_set()
    make_study(tmp_path, params_file, commitment=first)[0].run()
    with pytest.raises(nav_holdout.CommitmentError):
        make_study(tmp_path, params_file, commitment=second)[0].run()


def test_finalists_keep_their_recordings_and_the_rest_are_dropped(
    tmp_path: Path, params_file: Path
) -> None:
    folder = tmp_path / "rec"
    folder.mkdir()
    runner = fakes.FormulaRunner(formula, recordings=folder)
    make_study(tmp_path, params_file, runner)[0].run()
    kept = {p.name for p in folder.iterdir()}
    lines = ledger(tmp_path / "study")
    by_name = {f"rec_{i:04d}.mcap": line for i, line in enumerate(lines)}
    assert kept == {n for n, line in by_name.items() if line["phase"] in ("baseline", "finalist")}


def test_keep_all_recordings(tmp_path: Path, params_file: Path) -> None:
    folder = tmp_path / "rec"
    folder.mkdir()
    runner = fakes.FormulaRunner(formula, recordings=folder)
    make_study(tmp_path, params_file, runner, keep_recordings="all")[0].run()
    assert len(list(folder.iterdir())) == len(runner.calls)


def test_show_prints_every_candidate(tmp_path: Path, params_file: Path) -> None:
    make_study(tmp_path, params_file)[0].run()
    table = nav_study.show(tmp_path / "study")
    assert "c0000" in table and "speed" in table and "feasible" in table


def test_the_params_file_must_match_the_space(tmp_path: Path) -> None:
    other = tmp_path / "baseline.yaml"
    other.write_text("ctl:\n  speed: 5\n")  # no ctl.gain
    study, runner = make_study(tmp_path, other)
    with pytest.raises(ValueError, match="ctl.gain"):
        study.run()
    assert runner.calls == []


def test_the_driver_catalogue_is_checked_before_any_trial(
    tmp_path: Path, params_file: Path
) -> None:
    study, runner = make_study(tmp_path, params_file)
    study.catalogue = ({"properties": {}}, {})
    with pytest.raises(ValueError, match="catalogue"):
        study.run()
    assert runner.calls == []


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            names |= {base, *(f"{base}.{a.name}" for a in node.names)}
    return names


def test_only_runner_py_imports_the_trial_runner() -> None:
    package = Path(nav_study.__file__).parent
    for path in sorted(package.glob("*.py")):
        sink = {n for n in _imports(path) if n.startswith("bagel_mcp.sink")}
        assert bool(sink) == (path.name == "runner.py"), (path.name, sink)
    runner = _imports(package / "runner.py")
    assert "bagel_mcp.sink.publish.trials.local" in runner


def test_search_imports_neither_the_runner_nor_the_holdout_nor_results() -> None:
    package = Path(nav_study.__file__).parent
    names = _imports(package / "search.py")
    forbidden = {"runner", "holdout", "study", "trial"}
    assert not [n for n in names if forbidden & set(n.split("."))], names
    assert not {n for n in names if n.startswith("bagel_mcp.sink")}


def test_the_study_directory_layout(tmp_path: Path, params_file: Path) -> None:
    make_study(tmp_path, params_file)[0].run()
    names = {p.name for p in (tmp_path / "study").iterdir()}
    assert {"study.json", "attempts.jsonl", "report.md"} <= names


def test_a_spent_holdout_set_is_refused_before_any_trial(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    commitment = holdout_set()
    for number in range(nav_holdout.BUDGET):
        nav_holdout.Holdout(commitment).evaluate(
            f"st_other{number}", nav_study.BASELINE, nav_space.Candidate("c0001", {"speed": 9}),
            fakes.objective(), lambda root: fakes.FormulaRunner(formula), repeats=1, min_gain=0.05,
        )  # fmt: skip
    study, runner = make_study(tmp_path, params_file, commitment=commitment)
    with pytest.raises(nav_holdout.SpentError):
        study.run()
    assert runner.calls == []


def test_an_infrastructure_failure_in_the_holdout_stops_the_study_for_resuming(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    commitment = holdout_set()
    down = fakes.FormulaRunner(
        formula, outcome=lambda i, c, p: TrialResult("infrastructure", detail="holdout engine down")
    )
    study, _ = make_study(tmp_path, params_file, holdout_runner=down, commitment=commitment)
    with pytest.raises(nav_study.StudyStopped, match="holdout engine down"):
        study.run()
    assert json.loads((tmp_path / "study" / "study.json").read_text())["status"] == "stopped"
    resumed, runner = make_study(tmp_path, params_file, commitment=commitment)
    assert resumed.run().accepted is True
    assert len(runner.calls) == 2 * 3 * 2  # only the holdout: every dev trial was in the ledger


class Described(fakes.FormulaRunner):
    def __init__(self, identity: dict) -> None:
        super().__init__(formula)
        self.identity = identity

    def describe(self) -> dict:
        return self.identity


@pytest.mark.parametrize(
    "change",
    [
        {"driver_image": "other@sha256:" + "b" * 64},
        {"limits": {"wall_seconds": 900}},
        {"scoring": {"robot_radius": 0.3}},
    ],
)
def test_a_changed_runner_or_scoring_config_is_refused_on_resume(
    tmp_path: Path, params_file: Path, change: dict
) -> None:
    identity = {
        "driver_image": "d@sha256:" + "a" * 64,
        "limits": {"wall_seconds": 600},
        "scoring": {},
    }
    first = Described(identity)
    first.interrupt_after = 5
    study, _ = make_study(tmp_path, params_file, first)
    with pytest.raises(KeyboardInterrupt):
        study.run()
    changed = Described({**identity, **change})
    again, _ = make_study(tmp_path, params_file, changed)
    with pytest.raises(nav_study.StudyError, match="runner"):
        again.run()
    assert changed.calls == []
    same, _ = make_study(tmp_path, params_file, Described(identity))
    same.run()  # an unchanged configuration resumes


def test_reordered_knobs_are_refused_on_resume(tmp_path: Path, params_file: Path) -> None:
    cut, _ = make_study(
        tmp_path, params_file, fakes.FormulaRunner(formula, interrupt_after=5), name="cut"
    )
    with pytest.raises(KeyboardInterrupt):
        cut.run()
    # The same knobs in another order number the grid differently: c0001 would mean another point.
    swapped = dict(SPACE, knobs=dict(reversed(list(SPACE["knobs"].items()))))
    runner = fakes.FormulaRunner(formula)
    again = nav_study.Study(
        tmp_path / "cut", nav_space.parse(swapped), fakes.objective(), nav_scenarios.parse(DEV),
        lambda root: runner, params_file=params_file,
        options=nav_study.Options(repeats=2, finalists=2),
    )  # fmt: skip
    with pytest.raises(nav_study.StudyError, match="settings"):
        again.run()
    assert runner.calls == []


def test_a_recorded_candidate_must_still_mean_the_same_knobs(
    tmp_path: Path, params_file: Path
) -> None:
    study, _ = make_study(tmp_path, params_file, fakes.FormulaRunner(formula, interrupt_after=5))
    with pytest.raises(KeyboardInterrupt):
        study.run()
    path = tmp_path / "study" / "attempts.jsonl"
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    for line in lines:
        if line["candidate_id"] == "c0001":
            line["knobs"] = {"speed": 7, "gain": True}
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    again, _ = make_study(tmp_path, params_file)
    with pytest.raises(nav_study.StudyError, match="c0001"):
        again.run()


def test_a_changed_min_gain_is_refused_rather_than_reusing_a_cached_decision(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    commitment = holdout_set()
    make_study(tmp_path, params_file, commitment=commitment)[0].run()
    stricter, runner = make_study(tmp_path, params_file, commitment=commitment, min_gain=0.9)
    with pytest.raises(nav_study.StudyError, match="settings"):
        stricter.run()
    assert runner.calls == []


def test_a_rerun_that_is_not_accepted_removes_the_earlier_exports(
    tmp_path: Path, params_file: Path
) -> None:
    study_dir = tmp_path / "study"
    study_dir.mkdir()
    for name in ("best_params.yaml", "best.diff"):
        (study_dir / name).write_text("left by an earlier decision\n")
    outcome = make_study(tmp_path, params_file)[0].run()  # no holdout: nothing is accepted
    assert outcome.accepted is False
    assert not (study_dir / "best_params.yaml").exists()
    assert not (study_dir / "best.diff").exists()


def test_a_resumed_study_skips_a_candidate_that_already_had_an_unscored_trial(
    tmp_path: Path, params_file: Path
) -> None:
    def outcome(i: int, candidate: object, params: dict) -> TrialResult | None:
        if candidate.knobs.get("speed") == 9:
            return TrialResult("crashed", exit_class="sut_exited", detail="x")
        return None

    first, _ = make_study(tmp_path, params_file, fakes.FormulaRunner(formula, outcome=outcome))
    first.run()
    crashed = {x["candidate_id"] for x in ledger(tmp_path / "study") if x["reason"] == "sut_exited"}
    # Lose the end of the exploring phase, as a kill between candidates would.
    path = tmp_path / "study" / "study.json"
    state = json.loads(path.read_text())
    del state["progress"]["explore"]
    path.write_text(json.dumps(state))
    again, runner = make_study(tmp_path, params_file)
    again.run()
    assert not [c for c, _ in runner.calls if c in crashed]


def test_the_wall_budget_spans_resumes(tmp_path: Path, params_file: Path) -> None:
    def study_with(name: str, runner: fakes.FormulaRunner, ticks: object) -> nav_study.Study:
        return nav_study.Study(
            tmp_path / name, nav_space.parse(SPACE), fakes.objective(), nav_scenarios.parse(DEV),
            lambda root: runner, params_file=params_file, clock=lambda: next(ticks),
            options=nav_study.Options(repeats=2, finalists=2, max_wall_minutes=120),
        )  # fmt: skip

    def explored(name: str) -> int:
        return len({x["candidate_id"] for x in ledger(tmp_path / name) if x["phase"] == "explore"})

    study_with("whole", fakes.FormulaRunner(formula), iter(range(0, 10**6, 600))).run()
    one_run = explored("whole")
    cut = fakes.FormulaRunner(formula, interrupt_after=10)
    with pytest.raises(KeyboardInterrupt):
        study_with("split", cut, iter(range(0, 10**6, 600))).run()
    study_with("split", fakes.FormulaRunner(formula), iter(range(0, 10**6, 600))).run()
    assert explored("split") <= one_run + 1  # a restart does not hand out a fresh budget


def test_a_no_holdout_resume_of_a_study_that_committed_to_a_set_is_refused(
    tmp_path: Path, params_file: Path, store: Path
) -> None:
    make_study(tmp_path, params_file, commitment=holdout_set())[0].run()
    with pytest.raises(nav_study.StudyError, match="holdout"):
        make_study(tmp_path, params_file)[0].run()
