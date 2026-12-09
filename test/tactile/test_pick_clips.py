"""pick-clips on the committed SYNTHETIC fixture, then tune from ground-truth labels (beta).

The labels are generated from the fixture's rendered ground truth
(``synthetic.DIGIT_PHASE`` / ``GELSIGHT_PHASE``), not from anyone's judgement.
"""

import csv
import itertools
import json
import pathlib

import pytest
import yaml

pytest.importorskip("cv2")

from bagel_mcp.pipeline.tasks.reduce.tactile import ReduceTactile
from bagel_mcp.tactile import __main__ as cli
from bagel_mcp.tactile import clips, tune
from bagel_mcp.tactile.config import DEFAULTS_FILE
from test.tactile import synthetic
from test.tactile.test_reduce_tactile_e2e import SENSORS

PHASES = {"DIGIT-D20001": synthetic.DIGIT_PHASE, "GS-MINI-2412": synthetic.GELSIGHT_PHASE}


@pytest.fixture
def pipeline(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """A pipeline file on the fixture, with an artifact dir no test run shares."""
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "ARTIFACT_DIRECTORY", str(tmp_path / "artifacts"))
    path = tmp_path / "p.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "t",
                "site": "s",
                "asset": "a",
                "path": str(synthetic.FIXTURE),
                "allow_failure": False,
                "cadence": {"topic": "/robot/status", "when": "once_at_end"},
                "tasks": [{"module": cli.TASK, "args": {"sensors": SENSORS}}],
            }
        )
    )
    return path


def _pick(pipeline: pathlib.Path, out: pathlib.Path) -> dict:
    return clips.pick_clips(pipeline, out, count=8, seconds=0.5)


def test_pick_writes_a_self_contained_folder(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    out = tmp_path / "lab"
    report = _pick(pipeline, out)
    manifest = json.loads((out / "clips.json").read_text())
    assert (out / "index.html").read_text() == clips.PAGE.read_text()
    assert (out / "labels.js").read_text() == clips.PAGE.with_name("labels.js").read_text()
    assert (out / "clips.js").read_text().startswith("window.TACTILE_CLIPS = ")
    assert set(manifest["sensors"]) == set(PHASES)
    assert 6 <= len(manifest["clips"]) <= 8  # clips a clip length apart may not all fit
    kinds = {c["picked_as"] for c in manifest["clips"]}
    assert {"press", "slip", "idle"} <= kinds
    for clip in manifest["clips"]:
        n = clip["n_frames"]
        assert len(list((out / "clips" / clip["id"]).glob("*.jpg"))) == n
        assert len(clip["contact_score"]) == len(clip["flow"]) == len(clip["timestamps_ns"]) == n
    for sensor_id in PHASES:
        spans = sorted(
            (c["first_frame_index"], c["first_frame_index"] + c["n_frames"])
            for c in manifest["clips"]
            if c["sensor_id"] == sensor_id
        )
        # At least one clip length apart, so one touch can't straddle the split.
        assert all(b[0] - a[1] >= a[1] - a[0] for a, b in itertools.pairwise(spans))
    assert report["sensors"]["DIGIT-D20001"]["calibration"] == "in_memory"
    # Nothing stored: picking never writes a calibration.
    assert not (tmp_path / "artifacts").exists() or not any((tmp_path / "artifacts").rglob("*.npy"))


def test_pick_is_deterministic(pipeline: pathlib.Path, tmp_path: pathlib.Path) -> None:
    _pick(pipeline, tmp_path / "a")
    _pick(pipeline, tmp_path / "b")
    assert (tmp_path / "a" / "clips.json").read_text().replace(str(tmp_path / "a"), "") == (
        tmp_path / "b" / "clips.json"
    ).read_text().replace(str(tmp_path / "b"), "")


def test_pick_refuses_a_non_empty_folder(pipeline: pathlib.Path, tmp_path: pathlib.Path) -> None:
    (tmp_path / "lab").mkdir()
    (tmp_path / "lab" / "keep.txt").write_text("x")
    with pytest.raises(tune.TuneError, match="--force"):
        _pick(pipeline, tmp_path / "lab")


STATEFUL = {
    "static": None,
    "time_local": {m: {"baseline": {"mode": "time_local"}} for m in ("digit", "gelsight_mini")},
    "drift": {m: {"drift": {"enabled": True}} for m in ("digit", "gelsight_mini")},
}


def _with_model_overrides(pipeline: pathlib.Path, overrides: dict | None) -> None:
    if overrides is None:
        return
    data = yaml.safe_load(pipeline.read_text())
    data["tasks"][0]["args"]["model_overrides"] = overrides
    pipeline.write_text(yaml.safe_dump(data))


@pytest.mark.parametrize("mode", list(STATEFUL))
def test_flow_matches_the_detector_where_it_is_in_contact(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, mode: str
) -> None:
    """In contact, the picked flow is the detector's own flow_mag_mean.

    Also with a time-local baseline or drift, whose reference changes during the run:
    the second pass must follow it, not measure against the stored reference.
    """
    _with_model_overrides(pipeline, STATEFUL[mode])
    out = tmp_path / "lab"
    _pick(pipeline, out)
    manifest = json.loads((out / "clips.json").read_text())
    for info in manifest["sensors"].values():
        assert info["tunable"] is (mode == "static")
    task = ReduceTactile(sensors=SENSORS, model_overrides=STATEFUL[mode])
    task.setup(path=str(synthetic.FIXTURE))
    _, _, result = task.analyze()
    frames = {(r["sensor_id"], r["frame_index"]): r for r in result.frames.to_pylist()}
    checked = 0
    for clip in manifest["clips"]:
        for i, flow in enumerate(clip["flow"]):
            row = frames[(clip["sensor_id"], clip["first_frame_index"] + i)]
            assert clip["contact_score"][i] == pytest.approx(row["contact_score"], abs=1e-6)
            if row["flow_mag_mean"] is not None:
                assert flow == pytest.approx(row["flow_mag_mean"], abs=1e-4)
                checked += 1
    assert checked > 0


def _ground_truth_labels(out: pathlib.Path) -> None:
    manifest = json.loads((out / "clips.json").read_text())
    with open(out / "labels.csv", "w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(tune.CSV_COLUMNS)

        def span(times: list[int], start: float, end: float) -> list[tuple[int, int]]:
            idx = [i for i, t in enumerate(times) if start <= (t - synthetic.START_NS) / 1e9 < end]
            return [(idx[0], idx[-1])] if idx else []

        for clip in manifest["clips"]:
            phase, times = PHASES[clip["sensor_id"]], clip["timestamps_ns"]
            base = [clip["id"], clip["sensor_id"]]
            contact = span(times, phase.press, phase.lifted)
            slip = span(times, phase.slide, phase.slide_end)
            if not contact:
                writer.writerow([*base, "no_contact", "", "", "", "", "test", "synthetic"])
            for a, b in contact:
                writer.writerow([*base, "contact", a, b, "", "", "test", "synthetic"])
            if contact and not slip:
                writer.writerow([*base, "no_slip", "", "", "", "", "test", "synthetic"])
            for a, b in slip:
                writer.writerow([*base, "slip", a, b, "", "", "test", "synthetic"])


def test_pick_label_tune_then_the_task_uses_the_override(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """The whole flow on the fixture. It has one touch per sensor, so the default
    minimums tune nothing; with them lowered, whatever is accepted loads in the task."""
    out = tmp_path / "lab"
    clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    _ground_truth_labels(out)
    strict = tune.tune(pipeline, out, dry_run=True)
    assert not strict["changed"]
    for sensor in strict["sensors"]:
        assert sensor["decisions"]["contact"].startswith("not tuned: ")
    defaults = DEFAULTS_FILE.read_bytes()
    small = {"holdout_every": 2, "min_clips": 2, "min_train": 1, "min_test": 1}
    dry = tune.tune(pipeline, out, dry_run=True, **small)
    report = tune.tune(pipeline, out, **small)
    assert {k: v for k, v in dry.items() if k not in ("dry_run", "written")} == {
        k: v for k, v in report.items() if k not in ("dry_run", "written")
    }
    assert DEFAULTS_FILE.read_bytes() == defaults
    args = yaml.safe_load(pipeline.read_text())["tasks"][0]["args"]
    task = ReduceTactile(**args)  # the written override loads in the real task
    for sensor in report["sensors"]:
        assert set(sensor["decisions"]) == {"contact", "slip"}
        unit = task._config.for_unit(sensor["sensor_model"], sensor["sensor_id"])
        for key, change in sensor["changes"].items():
            section, name = key.split(".")
            assert getattr(getattr(unit, section), name) == change["to"]


@pytest.mark.parametrize("mode", ["time_local", "drift"])
def test_tune_refuses_units_it_cannot_replay(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, mode: str
) -> None:
    """Clips can be picked and labelled, but tune points at the runbook instead."""
    _with_model_overrides(pipeline, STATEFUL[mode])
    out = tmp_path / "lab"
    clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    _ground_truth_labels(out)
    with pytest.raises(tune.TuneError, match=r"doc/runbooks/tactile_sensors.md \(step 6\)"):
        tune.tune(pipeline, out, dry_run=True)


def test_manifest_carries_lead_in_and_a_dataset_id(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _pick(pipeline, tmp_path / "a")
    clips.pick_clips(pipeline, tmp_path / "b", count=8, seconds=0.4)
    a = json.loads((tmp_path / "a" / "clips.json").read_text())
    b = json.loads((tmp_path / "b" / "clips.json").read_text())
    for clip in a["clips"]:
        assert len(clip["lead_in_scores"]) <= 2 * clip["n_frames"]
        assert len(clip["lead_in_scores"]) == min(2 * clip["n_frames"], clip["first_frame_index"])
        assert len(clip["lead_in_flow"]) == min(16, clip["first_frame_index"])
    # Different clips, different key: the page never restores one set's labels on another.
    assert a["dataset_id"] != b["dataset_id"]
    assert '"dataset_id"' in (tmp_path / "a" / "clips.js").read_text()
    assert "data.dataset_id" in clips.PAGE.read_text()


def test_tune_checks_the_stored_calibration_is_the_one_the_clips_used(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    import numpy as np

    from bagel_mcp.tactile.calibration import calibration_store

    out = tmp_path / "lab"
    clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    _ground_truth_labels(out)
    small = {"holdout_every": 2, "min_clips": 2, "min_train": 1, "min_test": 1}
    # Nothing stored yet (the picker stores nothing): accepted, and said so.
    report = tune.tune(pipeline, out, dry_run=True, **small)
    assert all(s["calibration"].startswith("no calibration stored") for s in report["sensors"])
    # A real run on the same log stores the same calibration: it matches.
    task = ReduceTactile(sensors=SENSORS)
    task.setup(path=str(synthetic.FIXTURE))
    _, _, result = task.analyze()  # the real store
    report = tune.tune(pipeline, out, dry_run=True, **small)
    assert all(s["calibration"] == "matches the stored calibration" for s in report["sensors"])
    # Recalibrated since (another reference stored): refused, pointing at the runbook.
    store = calibration_store()
    changed = result.calibrations["DIGIT-D20001"]
    changed.reference = np.clip(changed.reference + 7.0, 0, 255).astype(changed.reference.dtype)
    store.save(changed)
    with pytest.raises(tune.TuneError, match="stored calibration is not the one"):
        tune.tune(pipeline, out, dry_run=True, **small)


def test_manifest_paths_are_relative_to_the_folder(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    out = tmp_path / "deep" / "lab"
    _pick(pipeline, out)
    manifest = json.loads((out / "clips.json").read_text())
    assert manifest["created_by"] == clips.CREATED_BY
    assert manifest["pipeline"] == "../../p.yaml"
    assert not pathlib.Path(manifest["log"]).is_absolute()
    assert (out / manifest["log"]).resolve() == synthetic.FIXTURE.resolve()


def test_force_replaces_only_a_previous_pick_clips_folder(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    out = tmp_path / "lab"
    _pick(pipeline, out)
    (out / "labels.csv").write_text("clip_id,label\n")
    clips.pick_clips(pipeline, out, count=4, seconds=1.5, force=True)
    assert json.loads((out / "clips.json").read_text())["created_by"] == clips.CREATED_BY
    assert not (out / "labels.csv").exists()  # old labels moved aside, not deleted
    (kept,) = out.glob("replaced-*-labels.csv")
    assert kept.read_text() == "clip_id,label\n"


@pytest.mark.parametrize("case", ["no_marker", "foreign_file", "cwd", "home", "git"])
def test_force_never_deletes_what_pick_clips_did_not_make(
    pipeline: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    out = tmp_path / "target"
    out.mkdir()
    precious = out / "precious.txt"
    precious.write_text("keep me")
    if case == "foreign_file":
        _pick(pipeline, tmp_path / "lab")
        out = tmp_path / "lab"
        precious = out / "precious.txt"
        precious.write_text("keep me")
        match = "did not write"
    elif case == "no_marker":
        match = "no clips.json written by pick-clips"
    elif case == "cwd":
        monkeypatch.chdir(out)
        match = "current directory"
    elif case == "home":
        monkeypatch.setenv("HOME", str(out))
        match = "home directory"
    else:
        (out / ".git").mkdir()
        match = "git checkout"
    with pytest.raises(tune.TuneError, match=match):
        clips.pick_clips(pipeline, out, count=4, seconds=1.5, force=True)
    assert precious.read_text() == "keep me"


def test_force_refuses_an_ancestor_of_the_current_directory(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "a" / "b")
    with pytest.raises(tune.TuneError, match="current directory"):
        clips.prepare_out(tmp_path / "a", force=True)
    assert (tmp_path / "a" / "b").is_dir()


def test_pick_works_without_dist_metadata(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Docker images run Bagel from source, with no installed distribution."""
    import importlib.metadata

    def missing(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    _pick(pipeline, tmp_path / "lab")
    assert json.loads((tmp_path / "lab" / "clips.json").read_text())["bagel_version"] is None


# ---- combinations: recalibrate x stored calibration x overrides x drift/time_local ----

SMALL = {"holdout_every": 2, "min_clips": 2, "min_train": 1, "min_test": 1}


def _set_args(pipeline: pathlib.Path, **changes: object) -> None:
    data = yaml.safe_load(pipeline.read_text())
    data["tasks"][0]["args"].update(changes)
    pipeline.write_text(yaml.safe_dump(data))


def _store_a_calibration() -> None:
    """What a real run with recalibrate false and no stored calibration leaves behind."""
    task = ReduceTactile(sensors=SENSORS)
    task.setup(path=str(synthetic.FIXTURE))
    task.analyze()


@pytest.mark.parametrize("stored", [False, True])
def test_pick_refuses_recalibrate_true(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, stored: bool
) -> None:
    if stored:
        _store_a_calibration()
    _set_args(pipeline, recalibrate=True)
    with pytest.raises(tune.TuneError, match="then set recalibrate: false"):
        clips.pick_clips(pipeline, tmp_path / "lab", count=4, seconds=0.5)
    assert not (tmp_path / "lab").exists()  # refused before writing anything


@pytest.mark.parametrize("stored", [False, True])
def test_tune_refuses_recalibrate_true_set_after_picking(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, stored: bool
) -> None:
    if stored:
        _store_a_calibration()
    out = tmp_path / "lab"
    clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    _ground_truth_labels(out)
    tune.tune(pipeline, out, dry_run=True, **SMALL)  # fine with recalibrate false
    _set_args(pipeline, recalibrate=True)
    with pytest.raises(tune.TuneError, match="set recalibrate: false"):
        tune.tune(pipeline, out, dry_run=True, **SMALL)


def test_recalibrate_in_a_per_unit_override_is_refused_with_its_place(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    out = tmp_path / "lab"
    clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    _ground_truth_labels(out)
    _set_args(pipeline, overrides={"DIGIT-D20001": {"recalibrate": False}})
    for run in (
        lambda: clips.pick_clips(pipeline, tmp_path / "lab2", count=4, seconds=0.5),
        lambda: tune.tune(pipeline, out, dry_run=True, **SMALL),
    ):
        with pytest.raises(tune.TuneError, match="recalibrate is a task argument"):
            run()


def test_stored_calibration_reused_by_pick_matches_in_tune(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _store_a_calibration()
    out = tmp_path / "lab"
    report = clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    assert {s["calibration"] for s in report["sensors"].values()} == {"reused"}
    _ground_truth_labels(out)
    result = tune.tune(pipeline, out, dry_run=True, **SMALL)
    assert {s["calibration"] for s in result["sensors"]} == {"matches the stored calibration"}


def test_a_stale_stored_calibration_says_how_to_renew_it(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    _store_a_calibration()
    # A setting the reference depends on changes: the stored one no longer fits.
    _set_args(pipeline, overrides={"DIGIT-D20001": {"preprocess": {"blur_ksize": 3}}})
    with pytest.raises(tune.TuneError, match="run the pipeline once with recalibrate: true"):
        clips.pick_clips(pipeline, tmp_path / "lab", count=4, seconds=0.5)


@pytest.mark.parametrize(
    "unit",
    [{"drift": {"enabled": True}}, {"baseline": {"mode": "time_local"}}],
    ids=["drift", "time_local"],
)
def test_a_per_unit_drift_or_time_local_override_is_picked_but_not_tuned(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, unit: dict
) -> None:
    _set_args(pipeline, overrides={"DIGIT-D20001": unit})
    out = tmp_path / "lab"
    report = clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    manifest = json.loads((out / "clips.json").read_text())
    assert manifest["sensors"]["DIGIT-D20001"]["tunable"] is False
    assert manifest["sensors"]["GS-MINI-2412"]["tunable"] is True
    assert report["sensors"]["DIGIT-D20001"]["not_tunable_because"]
    _ground_truth_labels(out)
    with pytest.raises(tune.TuneError, match=r"DIGIT-D20001: .*step 6"):
        tune.tune(pipeline, out, dry_run=True, **SMALL)


def test_drift_switched_on_after_picking_is_refused_by_tune(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    out = tmp_path / "lab"
    clips.pick_clips(pipeline, out, count=12, seconds=0.5)
    _ground_truth_labels(out)
    _set_args(pipeline, overrides={"GS-MINI-2412": {"drift": {"enabled": True}}})
    with pytest.raises(tune.TuneError, match="GS-MINI-2412: drift.enabled is true"):
        tune.tune(pipeline, out, dry_run=True, **SMALL)


def test_cli_prints_config_errors_without_a_traceback(
    pipeline: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_args(pipeline, overrides={"DIGIT-D20001": {"contact": {"bogus": 1}}})
    monkeypatch.setattr(
        "sys.argv",
        ["bagel_mcp.tactile", "pick-clips", str(pipeline), "--out", str(tmp_path / "lab")],
    )
    with pytest.raises(SystemExit, match=r"(?s)^error: .*contact\.bogus"):
        cli.main()


def test_stalled_stamps_pick_the_same_clips(pipeline: pathlib.Path, tmp_path: pathlib.Path) -> None:
    """On a stalled-stamp copy the events are on log time; clips must still find them."""
    config = yaml.safe_load(pipeline.read_text())
    # Both logs are built here, so they share this CPU's float math (see the taxel
    # test of a repeated stamp); only the DIGIT's stamps differ.
    for name, stamp in (("n", None), ("s", lambda _: synthetic.START_NS)):
        log = synthetic.build(tmp_path / f"{name}.mcap", digit_stamp=stamp)
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump({**config, "path": str(log)}))
        _pick(path, tmp_path / name)
    picks = {
        name: [
            (c["sensor_id"], c["picked_as"], c["first_frame_index"], c["n_frames"], c["fps"])
            for c in json.loads((tmp_path / name / "clips.json").read_text())["clips"]
        ]
        for name in ("n", "s")
    }
    assert picks["s"] == picks["n"]
