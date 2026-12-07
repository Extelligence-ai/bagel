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
        "first_frame_index": 0,
        "contact_score": scores,
        "flow": flow,
    }


TRUTH = {
    "c01": ((5, 30), (12, 20)),
    "c02": ((8, 35), None),
    "c03": (None, None),
    "c04": ((3, 25), (10, 18)),
    "c05": ((10, 38), (20, 30)),
    "c06": (None, None),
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
def folder(tmp_path: pathlib.Path) -> pathlib.Path:
    """A labelling folder (manifest + labels.csv) and a pipeline file next to it."""
    out = tmp_path / "lab"
    out.mkdir()
    manifest = {
        "beta": True,
        "sensors": {
            SENSOR: {
                "sensor_model": MODEL,
                "topic": "/gel/image_raw",
                "feature_settings": tune.feature_settings(_config()),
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


def _examples(folder: pathlib.Path) -> list[tune.Example]:
    clips = _clips(folder)
    labels = tune.read_labels(folder / "labels.csv", clips)
    return [
        tune.Example(c, clips[c]["contact_score"], clips[c]["flow"], labels[c])
        for c in sorted(clips)
    ]


def test_tuning_is_deterministic_and_finds_the_labelled_separation(folder: pathlib.Path) -> None:
    config = _config({SENSOR: {"slip": {"slip_thresh": 2.0}}})
    first = tune.tune_sensor(SENSOR, MODEL, _examples(folder), config, 3, 3)
    second = tune.tune_sensor(SENSOR, MODEL, _examples(folder), config, 3, 3)
    assert first == second
    assert first.train_clips == ["c01", "c02", "c04", "c05"]
    assert first.test_clips == ["c03", "c06"]
    assert 0.15 < first.after.slip_thresh < 1.2  # between hold flow and slip flow
    assert first.before.slip_thresh == 2.0
    train = first.metrics["train"]
    assert train["before"]["slip"]["recall"] == 0.0
    assert train["after"]["slip"] == {"precision": 1.0, "recall": 1.0, "f1": 1.0}
    assert train["after"]["contact"]["f1"] >= train["before"]["contact"]["f1"]


def test_contact_thresholds_move_above_a_noise_floor(folder: pathlib.Path) -> None:
    """Idle frames that score above on_thresh (a bright gel) push on_thresh up."""
    clips = _clips(folder)
    for clip in clips.values():  # idle noise at 0.02, contact at 0.06
        clip["contact_score"] = [0.06 if s > 0.05 else 0.02 for s in clip["contact_score"]]
    labels = tune.read_labels(folder / "labels.csv", clips)
    examples = [
        tune.Example(c, clips[c]["contact_score"], clips[c]["flow"], labels[c])
        for c in sorted(clips)
    ]
    result = tune.tune_sensor(SENSOR, MODEL, examples, _config(), 3, 3)
    assert 0.02 < result.after.off_thresh <= result.after.on_thresh < 0.06
    # The held-out clips are idle: today every frame reads as contact, after tuning none.
    assert result.metrics["test"]["before"]["contact"]["precision"] == 0.0
    assert result.metrics["test"]["after"]["contact"]["precision"] is None
    train = result.metrics["train"]
    # Not 1.0: contact is causal and holds m_off frames past each labelled release.
    assert train["after"]["contact"]["precision"] > 0.9 > train["before"]["contact"]["precision"]


def test_split_is_every_nth_clip_by_id() -> None:
    assert tune.split(["c03", "c01", "c02", "c04"], 2) == (["c01", "c03"], ["c02", "c04"])


# ---- writing the override ------------------------------------------------------


def test_dry_run_writes_nothing(folder: pathlib.Path) -> None:
    pipeline = folder.parent / "p.yaml"
    before = pipeline.read_bytes()
    report = tune.tune(pipeline, folder, dry_run=True)
    assert report["changed"] and report["written"] == []
    assert pipeline.read_bytes() == before
    assert not pipeline.with_name("p.yaml.bak").exists()
    assert "Dry run" in tune.summary(report)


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
    assert resolved.slip.slip_thresh == unit["slip"]["slip_thresh"]
    for key, change in changes.items():
        section, name = key.split(".")
        assert getattr(getattr(resolved, section), name) == change["to"]
    # The bundled defaults are untouched, on disk and as loaded.
    assert DEFAULTS_FILE.read_bytes() == defaults
    assert TactileConfig.load().model(MODEL).slip.slip_thresh == 0.5
    # Tuning again from the written file changes nothing more.
    again = tune.tune(pipeline, folder)
    assert not again["changed"] and again["written"] == []


def test_changed_detection_settings_invalidate_the_clips(folder: pathlib.Path) -> None:
    pipeline = folder.parent / "p.yaml"
    data = yaml.safe_load(pipeline.read_text())
    data["tasks"][0]["args"]["overrides"][SENSOR]["contact"] = {"k_sigma": 6.0}
    pipeline.write_text(yaml.safe_dump(data))
    with pytest.raises(tune.TuneError, match="pick the clips again"):
        tune.tune(pipeline, folder, dry_run=True)


def test_too_few_labelled_clips_is_an_error(folder: pathlib.Path) -> None:
    (folder / "labels.csv").write_text(_labels_csv({"c01": TRUTH["c01"]}))
    with pytest.raises(tune.TuneError, match="label at least 3"):
        tune.tune(folder.parent / "p.yaml", folder, dry_run=True)
