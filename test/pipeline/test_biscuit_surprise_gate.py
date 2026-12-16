"""Tests for the Biscuit surprise gate (`bagel_mcp.pipeline.gates.biscuit_surprise`).

A recorded 60 s two-joint arm log (`test._fixtures.biscuit`) with a synthetic
command/response pair: a 0.3 rad bump on `shoulder_lift` at t=23..25 s that should
alarm, and a command far outside the training range at t=43..46 s that should come
back `ood`. The gate's `runtime.load` is pointed at a stub scorer
(`test._fixtures.biscuit_stub`) over a stub bundle; one test runs Biscuit's real
adapter when Biscuit is installed and `BISCUIT_TEST_BUNDLE` names an exported bundle.
"""

import json
import os
import pathlib
import sys
from unittest.mock import patch

import pytest

pytest.importorskip("onnxruntime")  # the `biscuit` extra; host-tests installs it
pytest.importorskip("onnx")  # dev group: builds the stub model

import numpy as np

from bagel_mcp.pipeline import base
from bagel_mcp.pipeline.biscuit import runtime
from bagel_mcp.pipeline.gates import biscuit_surprise
from test._fixtures import biscuit as fixture
from test._fixtures import biscuit_stub as stub

GATE = "bagel_mcp.pipeline.gates.biscuit_surprise"
SNIP_AND_WRITE = [
    {"module": "bagel_mcp.pipeline.tasks.snippet.mcap", "lookback": {"last": 10, "unit": "second"}},
    {"module": "bagel_mcp.pipeline.tasks.write_annotations"},
]


@pytest.fixture
def model(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """A stub bundle, with the gate's runtime pointed at the stub scorer."""
    monkeypatch.setattr(runtime, "load", stub.load)
    return fixture.write_bundle(tmp_path / "bundle")


def _args(model: pathlib.Path, **overrides: object) -> dict:
    fields = ["position[0]", "position[1]"]
    return {
        "command": {"topic": "/arm/command", "fields": fields},
        "state": {"topic": "/arm/state", "fields": fields},
        "joints": fixture.JOINTS,
        "units": "rad",
        "bundle_dir": str(model),
        **overrides,
    }


def _pipeline(log: pathlib.Path, args: dict, tasks: list[dict] = SNIP_AND_WRITE) -> base.Pipeline:
    return base.Pipeline.build(
        {
            "name": "biscuit_watch",
            "site": "lab",
            "asset": "arm",
            "path": str(log),
            "allow_failure": False,
            "cadence": {"topic": "/arm/state", "when": {"every": 10, "unit": "second"}},
            "gates": [{"module": GATE, "lookback": {"last": 10, "unit": "second"}, "args": args}],
            "tasks": tasks,
        }
    )


def _offset(path: pathlib.Path) -> float:
    return round(float(path.stem) - fixture.EPOCH, 3)


def _labels(produced: list[pathlib.Path]) -> dict[float, dict]:
    return {
        _offset(p): json.loads(p.read_text())["biscuit_surprise"]
        for p in produced
        if p.suffix == ".json" and "task=write_annotations" in str(p)
    }


def _reviews(artifacts: pathlib.Path) -> dict[float, dict]:
    return {
        _offset(p): json.loads(p.read_text())
        for p in artifacts.glob("pipeline=biscuit_watch/task=biscuit_surprise/**/*.json")
    }


@pytest.fixture
def artifacts() -> pathlib.Path:
    from bagel_mcp.settings import settings

    return pathlib.Path(settings.ARTIFACT_DIRECTORY)


# --- end to end --------------------------------------------------------------------------


def test_bump_against_the_command_alarms_and_is_sliced_with_its_record(
    tmp_path: pathlib.Path, model: pathlib.Path, artifacts: pathlib.Path
) -> None:
    log = fixture.write_log(tmp_path / "arm.mcap")
    produced = _pipeline(log, _args(model)).run_all()

    labels = _labels(produced)
    assert sorted(labels) == [30.0]
    assert sorted(_offset(p) for p in produced if p.suffix == ".mcap") == [30.0]
    record = labels[30.0]
    assert record["schema"] == "biscuit.surprise/1"
    assert record["status"] == "alarm"
    assert record["reason"] is None
    assert record["likely_joint"] == "shoulder_lift"
    assert fixture.EPOCH + fixture.BUMP[0] <= record["t"] <= fixture.EPOCH + fixture.BUMP[1] + 1
    lift = {j["joint"]: j for j in record["per_joint"]}["shoulder_lift"]
    assert abs(lift["z"]) > 4 and lift["band_ratio"] > 1
    assert record["ood"]["command_novelty"] < record["ood"]["threshold"]
    assert set(record["provenance"]) == {
        "model_sha256",
        "calibration_sha256",
        "dataset_manifest_sha256",
        "code_commit",
    }
    assert record["provenance"]["dataset_manifest_sha256"] == fixture.MANIFEST_SHA256
    assert record["provenance"]["model_sha256"] == stub._sha256(model / "bundle.json")
    assert record["epistemic"] == {"disagreement": None, "threshold": 1.0, "members": 1}
    assert not any(isinstance(v, str) and " " in v for v in record.values())  # no prose


def test_command_outside_training_range_comes_back_ood_and_is_kept_for_review(
    tmp_path: pathlib.Path, model: pathlib.Path, artifacts: pathlib.Path
) -> None:
    log = fixture.write_log(tmp_path / "arm.mcap")
    produced = _pipeline(log, _args(model)).run_all()

    assert 50.0 not in _labels(produced)  # ood makes no alarm decision
    reviews = _reviews(artifacts)
    assert sorted(reviews) == [50.0]
    review = reviews[50.0]
    assert review["counts"]["ood"] > 0
    assert review["counts"]["alarm"] == 0
    assert review["beta"] is True
    assert {(r["status"], r["reason"]) for r in review["records"]} == {("ood", "ood_command")}
    assert review["reasons"] == {"ood_command": review["counts"]["ood"]}
    assert all(r["score"] is not None for r in review["records"])
    assert all(r["ood"]["command_novelty"] > 3.0 for r in review["records"])
    times = [r["t"] - fixture.EPOCH for r in review["records"]]
    assert min(times) >= fixture.FAR_COMMAND[0] - 0.2
    assert max(times) <= fixture.FAR_COMMAND[1] + 0.2


def test_silent_state_topic_abstains_instead_of_alarming(
    tmp_path: pathlib.Path, model: pathlib.Path, artifacts: pathlib.Path
) -> None:
    log = fixture.write_log(tmp_path / "arm.mcap", silent=True)
    produced = _pipeline(log, _args(model)).run_all()

    assert sorted(_labels(produced)) == [30.0]
    reviews = _reviews(artifacts)
    assert sorted(reviews) == [20.0, 50.0]
    assert reviews[20.0]["counts"]["abstain"] > 0
    stale = reviews[20.0]["records"]
    assert {(r["status"], r["reason"]) for r in stale} == {("abstain", "stale_input")}
    assert all(r["score"] is None for r in stale)
    assert all(j["z"] is None for r in stale for j in r["per_joint"])  # one topic, all joints


def test_a_clean_log_passes_nothing_and_records_nothing(
    tmp_path: pathlib.Path, model: pathlib.Path, artifacts: pathlib.Path
) -> None:
    log = fixture.write_log(tmp_path / "arm.mcap")
    gate = biscuit_surprise.BiscuitSurprise(**_args(model))
    gate.setup(path=str(log))
    gate._name, gate._pipeline, gate._site, gate._asset = "g", "p", "s", "a"
    # Score only the first 20 s: no bump, no far command.
    passed = [
        gate.evaluate(fixture.EPOCH + t, base.Lookback(last=10, unit=base.Unit.SECOND))
        for t in (0.0, 10.0, 20.0)
    ]
    assert passed == [False, False, False]
    assert _reviews(artifacts) == {}


# --- the runtime -------------------------------------------------------------------------


def test_disagreeing_ensemble_abstains(tmp_path: pathlib.Path) -> None:
    scorer = stub.load(fixture.write_bundle(tmp_path / "ensemble", alphas=(0.2, 0.9)))
    _, commands, readings = fixture.simulate()
    rows = slice(0, 200)
    records = scorer.score(
        0, readings[rows], np.zeros_like(readings[rows]), commands[rows], score_from=0
    )
    statuses = {(r["status"], r["reason"]) for r in records}
    assert ("abstain", "disagreement") in statuses
    assert "alarm" not in {status for status, _ in statuses}
    disagreeing = [r for r in records if r["reason"] == "disagreement"]
    assert all(r["score"] is not None for r in disagreeing)
    assert all(r["epistemic"]["disagreement"] > 1.0 for r in disagreeing)


def test_alarm_needs_k_of_n_surprising_steps(tmp_path: pathlib.Path) -> None:
    strict = fixture.write_bundle(
        tmp_path / "strict", alarm={"score_threshold": 0.9999, "k": 5, "n": 5}
    )
    _, commands, readings = fixture.simulate()
    readings, commands = readings[:100].copy(), commands[:100]
    ages = np.zeros_like(readings)
    # One surprising sample is seen by at most a horizon's worth of forecasts (plus one
    # as history), so a 5-of-5 rule holds it back; a sustained bump gets through.
    spike = readings.copy()
    spike[60, 1] += 0.3
    statuses = [r["status"] for r in stub.load(strict).score(0, spike, ages, commands, 0)]
    assert "alarm" not in statuses
    bump = readings.copy()
    bump[60:75, 1] += 0.3
    statuses = [r["status"] for r in stub.load(strict).score(0, bump, ages, commands, 0)]
    assert "alarm" in statuses


def test_alarm_state_carries_across_calls(model: pathlib.Path) -> None:
    scorer = stub.load(model)
    _, commands, readings = fixture.simulate()
    readings = readings[:100].copy()
    readings[50:60, 1] += 0.3
    ages = np.zeros_like(readings)
    first = scorer.score(0, readings[:51], ages[:51], commands[:51], score_from=0)
    second = scorer.score(0, readings, ages, commands, score_from=51)
    assert first[-1]["status"] == "ok"  # one candidate step so far
    assert second[0]["status"] == "alarm"


# --- config errors -----------------------------------------------------------------------


def test_missing_biscuit_runtime_says_how_to_install(tmp_path: pathlib.Path) -> None:
    bundle = fixture.write_bundle(tmp_path / "bundle")
    missing = dict.fromkeys(("biscuit", "biscuit.surprise", "biscuit.surprise.bagel_scorer"))
    with (
        patch.dict(sys.modules, missing),
        pytest.raises(ModuleNotFoundError, match=r"biscuit-robotics\[surprise\]"),
    ):
        biscuit_surprise.BiscuitSurprise(**_args(bundle))


def test_degrees_are_converted_to_the_bundle_radians(model: pathlib.Path) -> None:
    gate = biscuit_surprise.BiscuitSurprise(**_args(model, units=["deg", "rad"]))
    assert gate._scale.tolist() == pytest.approx([np.pi / 180, 1.0])


def test_units_the_gate_cannot_convert_are_refused(model: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="'percent' cannot be converted"):
        biscuit_surprise.BiscuitSurprise(**_args(model, units="percent"))


def test_joints_must_match_the_model(model: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="joints"):
        biscuit_surprise.BiscuitSurprise(**_args(model, joints=["shoulder_lift", "shoulder_pan"]))


def test_fields_must_cover_every_joint(model: pathlib.Path) -> None:
    args = _args(model)
    args["state"] = {"topic": "/arm/state", "fields": ["position[0]"]}
    with pytest.raises(ValueError, match="1 fields for 2 joints"):
        biscuit_surprise.BiscuitSurprise(**args)


def test_fields_are_paths_not_sql(model: pathlib.Path) -> None:
    args = _args(model)
    args["command"] = {"topic": "/arm/command", "fields": ["position[0]", "x'); DROP"]}
    with pytest.raises(ValueError, match="dotted path"):
        biscuit_surprise.BiscuitSurprise(**args)


def test_changed_bundle_file_is_refused(model: pathlib.Path) -> None:
    settings = model / "alarm_settings.json"
    settings.write_text(settings.read_text().replace("0.9999", "0.5"))
    with pytest.raises(ValueError, match="differs from bundle.json"):
        biscuit_surprise.BiscuitSurprise(**_args(model))


def test_missing_bundle(tmp_path: pathlib.Path) -> None:
    with pytest.raises(FileNotFoundError, match=r"bundle\.json"):
        biscuit_surprise.BiscuitSurprise(**_args(tmp_path / "none"))


def test_frame_lookback_is_refused(tmp_path: pathlib.Path, model: pathlib.Path) -> None:
    gate = biscuit_surprise.BiscuitSurprise(**_args(model))
    with pytest.raises(ValueError, match="time-based lookback"):
        gate.evaluate(fixture.EPOCH, base.Lookback(last=10, unit=base.Unit.FRAME))


def test_runtime_imports_no_torch_or_mujoco() -> None:
    assert "torch" not in runtime.__dict__ and "mujoco" not in runtime.__dict__
    source = (
        pathlib.Path(runtime.__file__).read_text()
        + pathlib.Path(biscuit_surprise.__file__).read_text()
    )
    assert "import torch" not in source and "import mujoco" not in source


def test_every_record_matches_the_vendored_schema(tmp_path: pathlib.Path) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(
        (pathlib.Path(runtime.__file__).parent / "biscuit.surprise-1.schema.json").read_text()
    )
    assert schema["title"] == runtime.SCHEMA
    scorer = stub.load(fixture.write_bundle(tmp_path / "ensemble", alphas=(0.5, 0.55)))
    _, commands, readings = fixture.simulate()
    ages = np.zeros_like(readings)
    ages[300:320, 1] = 1.0  # one joint stale: abstain, null score, null z for that joint
    ages[880:890] = 1.0  # stale input during the far command outranks ood
    records = scorer.score(0, readings, ages, commands, score_from=0)
    assert {(r["status"], r["reason"]) for r in records} == {
        ("ok", None),
        ("alarm", None),
        ("ood", "ood_command"),
        ("abstain", "stale_input"),
        ("abstain", "disagreement"),
    }
    by_t = {round(r["t"] * fixture.RATE_HZ): r for r in records}
    assert by_t[310]["per_joint"][0]["z"] is not None
    assert by_t[310]["per_joint"][1]["z"] is None and by_t[310]["score"] is None
    assert by_t[885]["reason"] == "stale_input"  # inside the far command (860..920)
    validator = jsonschema.Draft202012Validator(schema)
    for record in records:
        validator.validate(record)
    assert all(r["epistemic"]["members"] == 2 for r in records)


# --- Biscuit's real adapter ---------------------------------------------------------------


def test_real_biscuit_adapter_runs_the_gate(
    tmp_path: pathlib.Path, artifacts: pathlib.Path
) -> None:
    """Runs only with `biscuit-robotics[surprise]` installed and BISCUIT_TEST_BUNDLE set."""
    bundle = os.environ.get("BISCUIT_TEST_BUNDLE")
    if not bundle:
        pytest.skip("set BISCUIT_TEST_BUNDLE to an exported Biscuit bundle to run this")
    pytest.importorskip("biscuit.surprise.bagel_scorer")
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(
        json.loads(
            (pathlib.Path(runtime.__file__).parent / "biscuit.surprise-1.schema.json").read_text()
        )
    )
    spec = runtime.load(bundle).spec
    assert spec.units == ("rad",) * len(spec.joints)
    log = fixture.write_joint_log(tmp_path / "arm.mcap", len(spec.joints), spec.rate_hz, 40)
    fields = [f"position[{i}]" for i in range(len(spec.joints))]
    args = {
        "command": {"topic": "/arm/command", "fields": fields},
        "state": {"topic": "/arm/state", "fields": fields},
        "joints": list(spec.joints),
        "units": "rad",
        "bundle_dir": bundle,
    }
    gate = biscuit_surprise.BiscuitSurprise(**args)
    gate.setup(path=str(log))
    gate._name, gate._pipeline, gate._site, gate._asset = "g", "p", "s", "a"
    gate._log_id = "real"
    records = []
    real_score = gate._scorer.score

    def recording(*a: object, **k: object) -> list[dict]:
        out = real_score(*a, **k)
        records.extend(out)
        return out

    gate._scorer.score = recording
    for t in range(0, 41, 10):
        gate.evaluate(fixture.EPOCH + t, base.Lookback(last=10, unit=base.Unit.SECOND))
    assert len(records) > 100  # every feature step after the first full window
    manifest_sha256 = stub._sha256(pathlib.Path(bundle) / "bundle.json")
    for record in records:
        validator.validate(record)
        assert record["provenance"]["model_sha256"] == manifest_sha256
    steps = [round(r["t"] * spec.rate_hz) for r in records]
    assert steps == sorted(set(steps))  # forward in time, no step scored twice
    assert all(step % spec.feature_every_steps == 0 for step in steps)
