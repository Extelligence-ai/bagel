"""Tune on your own data (beta): labels CSV, deterministic tuning, override writing.

No OpenCV and no recording: the clips here are SYNTHETIC per-frame numbers written
straight into a ``clips.json``, with labels generated from the same ground truth.
(``test_pick_clips.py`` covers the picker on the synthetic MCAP fixture.)
"""

import json
import pathlib

import pytest
import yaml

from bagel_mcp.tactile import tune
from bagel_mcp.tactile.config import DEFAULTS_FILE, ModelConfig, TactileConfig

SENSOR = "GEL-1"
MODEL = "digit"


def _clip(
    clip_id: str, contact: tuple[int, int] | None, slip: tuple[int, int] | None, n: int = 40
) -> dict:
    """A clip whose score is 0.06 in contact (0.002 idle) and flow 1.2 while slipping."""
    scores, flow = [], []
    for i in range(n):
        touching = contact is not None and contact[0] <= i <= contact[1]
        slipping = slip is not None and slip[0] <= i <= slip[1]
        scores.append(0.06 if touching else 0.002 + 0.0001 * (i % 3))
        flow.append((1.2 if slipping else 0.15) if touching else None)
    return {
        "id": clip_id,
        "sensor_id": SENSOR,
        "n_frames": n,
        # Clips far apart in the recording: each one is its own group in the split.
        "first_frame_index": 1000 * int(clip_id[1:]),
        "contact_score": scores,
        "flow": flow,
    }


# Held out with --holdout-every 3: c03, c06, c09, c12 (2 touches with slips, 1 touch
# without, 1 idle), so both parts have 2+ held-out segments and 3+ for training.
TRUTH = {
    "c01": ((5, 30), (12, 20)),
    "c02": ((8, 35), None),
    "c03": (None, None),
    "c04": ((3, 25), (10, 18)),
    "c05": ((10, 38), (20, 30)),
    "c06": ((6, 30), None),
    "c07": ((4, 33), (15, 24)),
    "c08": (None, None),
    "c09": ((7, 36), (14, 22)),
    "c10": ((9, 31), None),
    "c11": ((2, 28), (11, 19)),
    "c12": ((5, 34), (18, 27)),
}


def _labels_csv(truth: dict) -> str:
    rows = ["clip_id,sensor_id,label,start_frame,end_frame,labeller,provenance"]
    for clip_id, (contact, slip) in truth.items():
        if contact is None:
            rows.append(f"{clip_id},{SENSOR},no_contact,,,test,synthetic")
            continue
        rows.append(f"{clip_id},{SENSOR},contact,{contact[0]},{contact[1]},test,synthetic")
        if slip is None:
            rows.append(f"{clip_id},{SENSOR},no_slip,,,test,synthetic")
        else:
            rows.append(f"{clip_id},{SENSOR},slip,{slip[0]},{slip[1]},test,synthetic")
    return "\n".join(rows) + "\n"


def _config(overrides: dict | None = None) -> ModelConfig:
    return TactileConfig.load(overrides=overrides).for_unit(MODEL, SENSOR)


@pytest.fixture
def folder(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """A labelling folder (manifest + labels.csv) and a pipeline file next to it.

    The calibration store is an empty one of this test's own (nothing stored yet).
    """
    from bagel_mcp.settings import settings

    monkeypatch.setattr(settings, "ARTIFACT_DIRECTORY", str(tmp_path / "artifacts"))
    out = tmp_path / "lab"
    out.mkdir()
    manifest = {
        "beta": True,
        "sensors": {
            SENSOR: {
                "sensor_model": MODEL,
                "topic": "/gel/image_raw",
                "feature_settings": tune.feature_settings(_config()),
                "calibration_id": "synthetic-clips",
            }
        },
        "clips": [_clip(c, *TRUTH[c]) for c in TRUTH],
    }
    (out / "clips.json").write_text(json.dumps(manifest))
    (out / "labels.csv").write_text(_labels_csv(TRUTH))
    (tmp_path / "p.yaml").write_text(
        "# my pipeline\n"
        + yaml.safe_dump(
            {
                "name": "t",
                "path": "log.mcap",
                "tasks": [
                    {
                        "module": tune.TASK,
                        "args": {
                            "sensors": [
                                {
                                    "topic": "/gel/image_raw",
                                    "sensor_model": MODEL,
                                    "sensor_id": SENSOR,
                                }
                            ],
                            # Shared on purpose: slip starts above this, so tuning must lower it.
                            "overrides": {SENSOR: {"slip": {"slip_thresh": 2.0}}},
                        },
                    }
                ],
            },
            sort_keys=False,
        )
    )
    return out


def _clips(folder: pathlib.Path) -> dict:
    return {c["id"]: c for c in json.loads((folder / "clips.json").read_text())["clips"]}


# ---- CSV parsing ----------------------------------------------------------------


def test_labels_parse_segments_and_whole_clip_flags(folder: pathlib.Path) -> None:
    labels = tune.read_labels(folder / "labels.csv", _clips(folder))
    assert labels["c01"].contact == [(5, 30)] and labels["c01"].slip == [(12, 20)]
    assert labels["c02"].no_slip and labels["c02"].has_slip_truth
    assert labels["c03"].no_contact and labels["c03"].has_contact_truth
    assert labels["c03"].has_slip_truth  # no contact implies no slip


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ("c99,GEL-1,contact,1,2", "unknown clip_id"),
        ("c01,GEL-1,touch,1,2", "is not one of"),
        ("c01,GEL-1,contact,5,2", "outside clip"),
        ("c01,GEL-1,slip,0,40", "outside clip"),
        ("c01,OTHER,contact,1,2", "is sensor"),
        ("c01,GEL-1,contact,a,2", "not a frame number"),
    ],
)
def test_bad_label_rows_are_refused(folder: pathlib.Path, row: str, message: str) -> None:
    path = folder / "bad.csv"
    path.write_text("clip_id,sensor_id,label,start_frame,end_frame\n" + row + "\n")
    with pytest.raises(tune.TuneError, match=message):
        tune.read_labels(path, _clips(folder))


def test_contradictory_labels_are_refused(folder: pathlib.Path) -> None:
    path = folder / "bad.csv"
    path.write_text(
        "clip_id,sensor_id,label,start_frame,end_frame\nc01,,no_slip,,\nc01,,slip,1,2\n"
    )
    with pytest.raises(tune.TuneError, match="both no_slip"):
        tune.read_labels(path, _clips(folder))


def test_the_labelling_page_columns_are_what_tune_reads() -> None:
    page = (pathlib.Path(tune.__file__).with_name("label_page") / "index.html").read_text()
    assert ",".join(f'"{c}"' for c in tune.CSV_COLUMNS).replace(" ", "") in page.replace(" ", "")
    assert "BETA" in page


# ---- tuning ---------------------------------------------------------------------


def _examples(folder: pathlib.Path, clips: dict | None = None) -> list[tune.Example]:
    clips = clips or _clips(folder)
    labels = tune.read_labels(folder / "labels.csv", clips)
    return [
        tune.Example(
            c, clips[c]["contact_score"], clips[c]["flow"], labels[c], clips[c]["first_frame_index"]
        )
        for c in sorted(clips)
    ]


def test_tuning_is_deterministic_and_finds_the_labelled_separation(folder: pathlib.Path) -> None:
    config = _config({SENSOR: {"slip": {"slip_thresh": 2.0}}})
    first = tune.tune_sensor(SENSOR, MODEL, _examples(folder), config, 3, 3)
    second = tune.tune_sensor(SENSOR, MODEL, _examples(folder), config, 3, 3)
    assert first == second
    assert first.test_clips == ["c03", "c06", "c09", "c12"]
    assert 0.15 < first.after.slip_thresh < 1.2  # between hold flow and slip flow
    assert first.before.slip_thresh == 2.0
    assert first.decisions["slip"].startswith("accepted: held-out F1 0.00 -> 1.00")
    # Contact already separates the labels: today's values are kept.
    assert first.decisions["contact"].startswith("kept")
    assert (first.after.on_thresh, first.after.off_thresh) == (0.01, 0.005)
    test = first.metrics["test"]
    assert test["before"]["slip"]["recall"] == 0.0
    assert test["after"]["slip"] == {"precision": 1.0, "recall": 1.0, "f1": 1.0}


def test_contact_thresholds_move_above_a_noise_floor(folder: pathlib.Path) -> None:
    """Idle frames that score above on_thresh (a bright gel) push on_thresh up."""
    clips = _clips(folder)
    for clip in clips.values():  # idle noise at 0.02, contact at 0.06
        clip["contact_score"] = [0.06 if s > 0.05 else 0.02 for s in clip["contact_score"]]
    result = tune.tune_sensor(SENSOR, MODEL, _examples(folder, clips), _config(), 3, 3)
    assert 0.02 < result.after.off_thresh <= result.after.on_thresh < 0.06
    assert result.decisions["contact"].startswith("accepted")
    test = result.metrics["test"]
    # Not 1.0: contact is causal and holds m_off frames past each labelled release.
    assert test["after"]["contact"]["precision"] > 0.9 > test["before"]["contact"]["precision"]


def test_a_proposal_that_does_not_beat_today_held_out_is_not_written(
    folder: pathlib.Path,
) -> None:
    """Training-only gains are not enough: the held-out F1 must improve by min_gain."""
    config = _config({SENSOR: {"slip": {"slip_thresh": 2.0}}})
    result = tune.tune_sensor(SENSOR, MODEL, _examples(folder), config, 3, 3, min_gain=1.5)
    assert result.proposed.slip_thresh != 2.0
    assert result.after == result.before
    assert "gain below 1.50" in result.decisions["slip"]


def test_too_few_segments_per_part_is_reported_not_tuned(folder: pathlib.Path) -> None:
    truth = {c: (contact, None) for c, (contact, _) in TRUTH.items()}  # no slips at all
    (folder / "labels.csv").write_text(_labels_csv(truth))
    config = _config({SENSOR: {"slip": {"slip_thresh": 2.0}}})
    result = tune.tune_sensor(SENSOR, MODEL, _examples(folder), config, 3, 3)
    assert result.decisions["slip"].startswith("not tuned: 0 labelled slip(s) in training")
    assert "need 3 and 2" in result.decisions["slip"]
    assert result.after.slip_thresh == 2.0


def test_the_grid_reaches_below_today_and_past_the_extremes() -> None:
    """Idle scores of exactly 0 and touches at 0.005 (under today's 0.01) separate."""
    assert any(0 < c < 0.005 for c in tune._candidates([0.0, 0.005], 0.01, 0.0, 1.0))
    constant = tune._candidates([0.8, 0.8], 2.0, 0.0, float("inf"))  # one flow value
    assert any(c < 0.8 for c in constant) and any(0.8 < c < 2.0 for c in constant)


def test_faint_touches_under_todays_threshold_are_found(folder: pathlib.Path) -> None:
    clips = _clips(folder)
    for clip in clips.values():  # idle exactly 0, touches at 0.005 (today: missed)
        clip["contact_score"] = [0.005 if s > 0.05 else 0.0 for s in clip["contact_score"]]
    result = tune.tune_sensor(SENSOR, MODEL, _examples(folder, clips), _config(), 3, 3)
    assert result.after.on_thresh < 0.005
    assert result.decisions["contact"].startswith("accepted: held-out F1 0.00")


def test_a_clip_opening_mid_contact_is_replayed_from_its_lead_in() -> None:
    """Codex's case: a press at 0.02 before the clip, then 0.007 (between today's
    off 0.005 and on 0.01) inside it. The detector stays in contact; a replay from a
    fresh idle machine would read no contact at all."""
    config = _config()
    t = tune.Thresholds(0.01, 0.005, 0.5)
    labels = tune.ClipLabels(contact=[(0, 9)])
    blind = tune.Example("c", [0.007] * 10, [None] * 10, labels)
    state, _, known, _ = tune.replay(blind, t, config)
    assert not any(known)  # without history the state can't be told: nothing scored
    assert tune.contact_metrics([blind], t, config)["recall"] is None
    led = tune.Example("c", [0.007] * 10, [None] * 10, labels, lead_in=[0.02] * 5)
    state, _, known, _ = tune.replay(led, t, config)
    assert all(known) and all(state)
    assert tune.contact_metrics([led], t, config)["recall"] == 1.0


def test_a_slip_running_into_the_clip_keeps_its_debounce_history() -> None:
    """Codex's case: with m_slip 2, flow over the threshold on the last lead-in frame
    and on frame 0 flags slip on frame 0 in the detector. A replay that resets the
    debounce at the clip start misses that slip entirely."""
    config = _config()
    assert config.slip.m_slip == 2
    t = tune.Thresholds(0.01, 0.005, 0.5)
    labels = tune.ClipLabels(contact=[(0, 5)], slip=[(0, 0)])
    scores, flow = [0.05] * 6, [1.2] + [0.1] * 5
    led = tune.Example(
        "c", scores, flow, labels, lead_in=[0.05] * 4, lead_in_flow=[0.1, 0.1, 0.1, 1.2]
    )
    _, slip, _, slip_known = tune.replay(led, t, config)
    assert slip[0] and all(slip_known)
    assert tune.slip_metrics([led], t, config, 0)["recall"] == 1.0
    # Without the lead-in's flow the first frame's slip can't be told: not scored,
    # rather than counted as a miss.
    blind = tune.Example("c", scores, flow, labels, lead_in=[0.05] * 4)
    _, slip, _, slip_known = tune.replay(blind, t, config)
    assert not slip_known[0] and all(slip_known[1:])
    assert tune.slip_metrics([blind], t, config, 0)["recall"] is None


def test_an_idle_lead_in_settles_the_state_quickly() -> None:
    config = _config()
    t = tune.Thresholds(0.01, 0.005, 0.5)
    ex = tune.Example("c", [0.0] * 3 + [0.05] * 5, [None] * 8, tune.ClipLabels(), lead_in=[0.0] * 5)
    state, _, known, _ = tune.replay(ex, t, config)
    assert all(known)
    assert state == [False] * 3 + [False] + [True] * 4  # m_on = 2: on from the 2nd frame


def test_today_and_the_candidate_are_compared_on_the_same_frames() -> None:
    """Codex's case: today 0.02/0.01 reads weak touches (0.007) as known idle; a candidate
    with off 0.005 leaves them unknown. Scored on different frames the candidate would
    "improve" by dropping its misses; on the common frames it gains nothing."""
    config = _config()
    today, wider = tune.Thresholds(0.02, 0.01, 0.5), tune.Thresholds(0.02, 0.005, 0.5)
    weak = tune.ClipLabels(contact=[(0, 19)])
    clips = [
        tune.Example("weak", [0.007] * 20, [None] * 20, weak, lead_in=[0.007] * 10),
        tune.Example("idle", [0.0] * 20, [None] * 20, tune.ClipLabels(no_contact=True)),
        tune.Example(
            "clear",
            [0.0] * 5 + [0.05] * 10 + [0.0] * 5,
            [None] * 20,
            tune.ClipLabels(contact=[(5, 14)]),
            lead_in=[0.0] * 10,
        ),
    ]
    alone = tune.contact_metrics(clips, wider, config)["f1"]
    assert alone > tune.contact_metrics(clips, today, config)["f1"]  # the trap
    old = tune.contact_metrics(clips, today, config, (wider,))["f1"]
    new = tune.contact_metrics(clips, wider, config, (today,))["f1"]
    assert new == old
    ok, why = tune._decide("contact", clips, today, wider, config, 3, 0.02)
    assert not ok and "gain below" in why
    # The 20 weak-touch frames, plus the 2 the idle clip (no lead-in) needs to settle.
    assert "22 of 60 labelled frames unsettled, excluded" in why


def test_split_keeps_clips_adjacent_in_time_together() -> None:
    def ex(clip_id: str, start: int) -> tune.Example:
        return tune.Example(clip_id, [0.0] * 10, [None] * 10, tune.ClipLabels(), start)

    examples = [ex("a", 0), ex("b", 10), ex("c", 100), ex("d", 200), ex("e", 205), ex("f", 400)]
    # Groups: {a, b} (back to back), {c}, {d, e} (overlapping), {f}; every 2nd held out.
    assert tune.split(examples, 2) == (["a", "b", "d", "e"], ["c", "f"])


def test_drift_and_time_local_units_are_refused() -> None:
    with pytest.raises(tune.TuneError, match="drift"):
        tune.check_replayable(_config({SENSOR: {"drift": {"enabled": True}}}), SENSOR)

    class TimeLocal:
        drift = _config().drift
        baseline = type("B", (), {"mode": "time_local"})()

    with pytest.raises(tune.TuneError, match="time_local"):
        tune.check_replayable(TimeLocal(), SENSOR)  # type: ignore[arg-type]
    tune.check_replayable(_config(), SENSOR)  # the static default is fine


def test_neutralised_cells_are_read_back() -> None:
    assert tune._cell("'=c01") == "=c01"
    assert tune._cell("'plain") == "'plain"
    assert tune._cell(" c01 ") == "c01"


# ---- writing the override ------------------------------------------------------


def test_dry_run_writes_nothing(folder: pathlib.Path) -> None:
    pipeline = folder.parent / "p.yaml"
    before = pipeline.read_bytes()
    report = tune.tune(pipeline, folder, dry_run=True)
    assert report["changed"] and report["written"] == []
    assert pipeline.read_bytes() == before
    assert not list(folder.parent.glob("*.bak"))
    text = tune.summary(report)
    assert "Dry run" in text and "held-out today" in text


def test_override_round_trips_through_config_and_defaults_stay(folder: pathlib.Path) -> None:
    pipeline = folder.parent / "p.yaml"
    defaults = DEFAULTS_FILE.read_bytes()
    original = pipeline.read_text()
    report = tune.tune(pipeline, folder)
    assert report["written"] == [str(pipeline), str(pipeline) + ".bak"]
    assert pipeline.with_name("p.yaml.bak").read_text() == original
    args = yaml.safe_load(pipeline.read_text())["tasks"][0]["args"]
    unit = args["overrides"][SENSOR]
    changes = report["sensors"][0]["changes"]
    assert unit["slip"]["slip_thresh"] == changes["slip.slip_thresh"]["to"]
    resolved = TactileConfig.load(overrides=args["overrides"]).for_unit(MODEL, SENSOR)
    for key, change in changes.items():
        section, name = key.split(".")
        assert getattr(getattr(resolved, section), name) == change["to"]
    # The bundled defaults are untouched, on disk and as loaded.
    assert DEFAULTS_FILE.read_bytes() == defaults
    assert TactileConfig.load().model(MODEL).slip.slip_thresh == 0.5
    # Tuning again from the written file changes nothing more.
    again = tune.tune(pipeline, folder)
    assert not again["changed"] and again["written"] == []


def test_backups_are_never_overwritten(folder: pathlib.Path) -> None:
    pipeline = folder.parent / "p.yaml"
    original = pipeline.read_text()
    tune.tune(pipeline, folder)
    first = pipeline.read_text()
    # Reset the slip override and tune again: a second, distinct backup is made.
    data = yaml.safe_load(first)
    data["tasks"][0]["args"]["overrides"][SENSOR]["slip"]["slip_thresh"] = 2.0
    pipeline.write_text(yaml.safe_dump(data, sort_keys=False))
    second_input = pipeline.read_text()
    report = tune.tune(pipeline, folder)
    assert pipeline.with_name("p.yaml.bak").read_text() == original
    stamped = pathlib.Path(report["written"][1])
    assert stamped.name.startswith("p.yaml.") and stamped.name.endswith(".bak")
    assert stamped.read_text() == second_input
    assert not list(folder.parent.glob(".p.yaml.*"))  # no temp file left behind


def test_a_failed_write_leaves_the_pipeline_intact(
    folder: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline = folder.parent / "p.yaml"
    original = pipeline.read_bytes()

    def boom(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tune.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        tune.tune(pipeline, folder)
    assert pipeline.read_bytes() == original
    assert not list(folder.parent.glob(".p.yaml.*"))


def test_changed_detection_settings_invalidate_the_clips(folder: pathlib.Path) -> None:
    pipeline = folder.parent / "p.yaml"
    data = yaml.safe_load(pipeline.read_text())
    data["tasks"][0]["args"]["overrides"][SENSOR]["contact"] = {"k_sigma": 6.0}
    pipeline.write_text(yaml.safe_dump(data))
    with pytest.raises(tune.TuneError, match="pick the clips again"):
        tune.tune(pipeline, folder, dry_run=True)


def test_too_few_labelled_clips_is_an_error(folder: pathlib.Path) -> None:
    few = {c: TRUTH[c] for c in ("c01", "c02", "c04", "c05", "c07")}
    (folder / "labels.csv").write_text(_labels_csv(few))
    with pytest.raises(tune.TuneError, match="5 labelled clip.s.; label at least 6"):
        tune.tune(folder.parent / "p.yaml", folder, dry_run=True)
