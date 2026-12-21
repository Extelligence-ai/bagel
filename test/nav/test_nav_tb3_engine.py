"""The TurtleBot3 + Nav2 + Gazebo sample through the real trial isolation.

Opt in with BAGEL_TEST_NAV_TB3=1. The nightly ``nav-sim`` workflow runs this on amd64 and
arm64 runners as root, with ``runsc``, a disposable local registry (BAGEL_TEST_REGISTRY)
and a loop-mounted ext4 scratch (BAGEL_TEST_SCRATCH); BAGEL_REQUIRE_NO_SKIPS=1 makes a skip
a failure. It is not part of the pull request checks: building the image takes minutes
and a study takes tens of them.

Two tests, in order:

1. The sample's acceptance table, applied as written. The baseline scenario runs twice
   with the same seed under ``runsc``:

   | check                                          | pass            | otherwise            |
   | baseline reaches its goal, real-time factor >= 0.5 | runtime runsc   | F1: operator / runc |
   | lidar publishes at >= 4 Hz                     | Gazebo's lidar  | F2: map ray-cast scan |
   | the two objective values within 10%            | repeats 3       | repeats 5             |

   The first two fail the test (the fallback is a change to the sample); the third
   decides the repeats the study uses. F1 is taken (both architectures missed real time
   under ``runsc``): ``setup-sample`` runs the simulator under ``runc``
   (``setup_sample.OPERATOR_SIMULATOR``), and the table is checked under that runtime.
   Every number is written to ``$BAGEL_NAV_SIM_OUT/checks.json``.
2. A three-candidate study over the example space (``examples/nav_tuning``), set up by
   ``setup-sample`` as a user's is; its report and ledger are copied to
   ``$BAGEL_NAV_SIM_OUT``.

Only uniquely labelled test containers and networks are removed.
"""

import json
import os
import platform
import shutil
import statistics
from pathlib import Path

import pytest
from mcap.reader import make_reader

from bagel_mcp.nav import __main__ as nav_cli
from bagel_mcp.nav import objective as nav_objective
from bagel_mcp.nav import scenarios as nav_scenarios
from bagel_mcp.nav import scores as nav_scores
from bagel_mcp.nav import setup_sample
from bagel_mcp.nav import space as nav_space
from bagel_mcp.nav.runner import load_catalogue, make_factory
from bagel_mcp.nav.space import Candidate
from bagel_mcp.sink.publish.trials import isolation
from bagel_mcp.sink.publish.trials.engine import Engine

REGISTRY = os.environ.get("BAGEL_TEST_REGISTRY")
SCRATCH = os.environ.get("BAGEL_TEST_SCRATCH")
OUT = Path(os.environ.get("BAGEL_NAV_SIM_OUT", "nav-sim-out"))
pytestmark = [
    pytest.mark.skipif(
        os.environ.get("BAGEL_TEST_NAV_TB3") != "1" or not REGISTRY or not SCRATCH,
        reason="the TurtleBot3 sample runs in the nightly nav-sim workflow",
    ),
    # The image build, two checks and a study of about twenty trials: far past the
    # suite's default per-test timeout. The workflow's own timeout is the bound.
    pytest.mark.timeout(6000),
]

MIN_REAL_TIME_FACTOR = 0.5
MIN_SCAN_HZ = 4.0
MAX_REPEAT_SPREAD = 0.10
NAV_CONFIG = {"robot_radius": 0.22}
CHECKS: dict = {}


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> setup_sample.Prepared:
    from bagel_mcp.sink.publish.trials.executor import SCRATCH_OWNER_FILE

    # Earlier tests on this host may have claimed the shared scratch: release that claim.
    (Path(SCRATCH) / SCRATCH_OWNER_FILE).unlink(missing_ok=True)
    folder = tmp_path_factory.mktemp("tb3")
    prepared = setup_sample.setup(
        "tb3", folder, registry=REGISTRY, scratch=SCRATCH, holdout_count=0
    )
    (folder / "nav_config.yaml").write_text(json.dumps(NAV_CONFIG))
    OUT.mkdir(parents=True, exist_ok=True)
    return prepared


def _scan_rate(recording: Path) -> tuple[float, float]:
    """Return (/scan messages per second, seconds the recording spans), in its own clock.

    The recorder runs with sim time, so message log times are sim seconds.
    """
    with open(recording, "rb") as stream:
        reader = make_reader(stream)
        summary = reader.get_summary()
        times = [m.log_time for _, _, m in reader.iter_messages(topics=["/scan"])]
    span = (summary.statistics.message_end_time - summary.statistics.message_start_time) / 1e9
    return (len(times) - 1) / ((times[-1] - times[0]) / 1e9), span


def _runtimes(root: Path, execution_id: str) -> dict:
    record = json.loads((root / "records" / f"{execution_id}.json").read_text())
    return record["provenance"]["runtimes"]


def test_the_acceptance_table(sample: setup_sample.Prepared) -> None:
    folder = sample.directory
    space = nav_space.load(folder / "space.yaml")
    schema, knobs = load_catalogue(sample.catalogue)
    declared = sorted(set(schema["properties"]) - {*knobs, *nav_space.SCENARIO_PARAMS})
    scenarios = nav_scenarios.load(folder / "scenarios.dev.yaml")
    objective = nav_objective.load(folder / "objective.yaml")
    config = nav_scores.NavConfig(**NAV_CONFIG)
    factory = make_factory(
        folder / "profile.json", space,
        driver_image=sample.images["driver"], software_image=sample.images["sut"],
        config=config, wall_seconds=600, declared_params=declared,
    )  # fmt: skip
    runner = factory(folder / "checks")
    params = scenarios.to_params(scenarios.scenarios[0], declared=declared)
    runs = []
    for repeat in (1, 2):
        result = runner.run(Candidate("c0000", {}), params)
        assert result.kind == "ok", (result.kind, result.exit_class, result.detail)
        said = json.loads((result.recording.parent / "result.json").read_text())
        scan_hz, span = _scan_rate(result.recording)
        report = nav_scores.score(result.recording, config)
        # Kept with the uploaded artifact: what the run said, what it recorded, how it scored.
        kept = OUT / f"check-{repeat}"
        kept.mkdir(parents=True, exist_ok=True)
        shutil.copy2(result.recording, kept / "recording.mcap")
        (kept / "result.json").write_text(json.dumps(said, indent=2))
        (kept / "scores.json").write_text(json.dumps(report, indent=2, default=str))
        runs.append(
            {
                "repeat": repeat,
                "real_time_factor": said["sim_seconds"] / said["wall_seconds"],
                "sim_seconds": said["sim_seconds"],
                "wall_seconds": said["wall_seconds"],
                "scan_hz_sim": scan_hz,
                "recording_span_s": span,
                "scored_duration_s": report["source"]["duration_s"],
                "objective": objective.evaluate(result.scores).value,
                "scores": result.scores,
                "not_ok": {
                    k: v["status"] for k, v in report["scores"].items() if v["status"] != "ok"
                },
                "runtimes": _runtimes(folder / "checks", result.execution_id),
            }
        )  # fmt: skip
    values = [run["objective"] for run in runs]
    spread = (
        abs(values[0] - values[1]) / statistics.mean(values)
        if None not in values and statistics.mean(values)
        else None
    )
    rtf = min(run["real_time_factor"] for run in runs)
    scan = min(run["scan_hz_sim"] for run in runs)
    reached = all(run["scores"].get("goals_reached_fraction") == 1.0 for run in runs)
    sut_runtime = "runc" if sample.operator_simulator else "runsc"
    CHECKS.update(
        {
            "architecture": platform.machine(),
            "runs": runs,
            "baseline_reaches_goal_rtf_ok": reached and rtf >= MIN_REAL_TIME_FACTOR,
            # Under runsc a miss means the sample needs F1 on this architecture. Where the
            # profile already runs the simulator under runc, F1 is what is being checked.
            "runtime": "runsc" if sut_runtime == "runsc" else "F1: operator/runc",
            "lidar": "gazebo gpu_lidar" if scan >= MIN_SCAN_HZ else "F2: map ray-cast scan",
            "repeat_spread": spread,
            "repeats": 3 if spread is not None and spread <= MAX_REPEAT_SPREAD else 5,
        }
    )
    (OUT / "checks.json").write_text(json.dumps(CHECKS, indent=2, sort_keys=True))
    for run in runs:
        assert run["runtimes"] == {"sut": sut_runtime, "driver": "runsc"}
        # The recorder's clock is the simulator's: the recording spans what the scores measure.
        assert run["recording_span_s"] == pytest.approx(run["scored_duration_s"], abs=0.5)
        assert run["not_ok"] == {}, run["not_ok"]
    assert reached, runs
    assert rtf >= MIN_REAL_TIME_FACTOR, f"real-time factor {rtf:.2f} under {sut_runtime}"
    assert scan >= MIN_SCAN_HZ, f"lidar at {scan:.2f} Hz: take F2"


def test_a_three_candidate_study_completes(
    sample: setup_sample.Prepared, capsys: pytest.CaptureFixture
) -> None:
    folder = sample.directory
    repeats = CHECKS.get("repeats", 3)
    study = folder / "study"
    code = nav_cli.main(
        [
            "tune",
            "--study", str(study),
            "--space", str(folder / "space.yaml"),
            "--objective", str(folder / "objective.yaml"),
            "--scenarios", str(folder / "scenarios.dev.yaml"),
            "--profile", str(folder / "profile.json"),
            "--driver-image", sample.images["driver"],
            "--sut-image", sample.images["sut"],
            "--catalogue", str(sample.catalogue),
            "--nav-config", str(folder / "nav_config.yaml"),
            "--finalists", "1",
            "--repeats", str(repeats),
            "--no-holdout",
        ]
    )  # fmt: skip
    output = capsys.readouterr()
    print(output.out, output.err)  # noqa: T201
    for name in ("report.md", "attempts.jsonl", "study.json"):
        if (study / name).exists():
            shutil.copy2(study / name, OUT / name)
    assert code == 0, output.err
    state = json.loads((study / "study.json").read_text())
    assert state["status"] == "done", state
    attempts = [json.loads(line) for line in (study / "attempts.jsonl").read_text().splitlines()]
    explored = {a["candidate_id"] for a in attempts if a["phase"] == "explore"}
    assert len(explored) == 3
    # Every trial ran to the end. A goal a candidate misses is a result, not a failure of
    # the loop: its recording is kept with the artifact.
    for attempt in attempts:
        if attempt["status"] != "scored":
            kept = list(study.rglob(f"{attempt['execution_id']}/**/recording.mcap"))
            for recording in kept:
                shutil.copy2(recording, OUT / f"missed-{attempt['seq']}.mcap")
    assert {a["exit_class"] for a in attempts} == {"ok"}, [
        (a["candidate_id"], a["exit_class"], a["reason"]) for a in attempts
    ]
    assert {a["reason"] for a in attempts} <= {None, "missing_score"}
    for attempt in attempts:
        if attempt["phase"] == "baseline":
            assert attempt["status"] == "scored", attempt
            assert attempt["score_status"] == {}, attempt["score_status"]
    assert not Engine().labelled("container", isolation.LABEL)
    assert not Engine().labelled("network", isolation.LABEL)
