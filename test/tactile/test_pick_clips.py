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
    return clips.pick_clips(pipeline, out, count=8, seconds=1.5)


def test_pick_writes_a_self_contained_folder(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    out = tmp_path / "lab"
    report = _pick(pipeline, out)
    manifest = json.loads((out / "clips.json").read_text())
    assert (out / "index.html").read_text() == clips.PAGE.read_text()
    assert (out / "clips.js").read_text().startswith("window.TACTILE_CLIPS = ")
    assert set(manifest["sensors"]) == set(PHASES)
    assert 6 <= len(manifest["clips"]) <= 8  # 1.5 s clips do not always pack 4 into 7 s
    kinds = {c["picked_as"] for c in manifest["clips"]}
    assert {"press", "slip", "idle"} <= kinds
    for clip in manifest["clips"]:
        n = clip["n_frames"]
        assert len(list((out / "clips" / clip["id"]).glob("*.jpg"))) == n
        assert len(clip["contact_score"]) == len(clip["flow"]) == len(clip["timestamps_ns"]) == n
    # Clips of one sensor never overlap.
    for sensor_id in PHASES:
        spans = sorted(
            (c["first_frame_index"], c["first_frame_index"] + c["n_frames"])
            for c in manifest["clips"]
            if c["sensor_id"] == sensor_id
        )
        assert all(a[1] <= b[0] for a, b in itertools.pairwise(spans))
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


def test_flow_matches_the_detector_where_it_is_in_contact(
    pipeline: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """In contact, the picked flow is the detector's own flow_mag_mean."""
    out = tmp_path / "lab"
    _pick(pipeline, out)
    manifest = json.loads((out / "clips.json").read_text())
    task = ReduceTactile(sensors=SENSORS)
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
    out = tmp_path / "lab"
    _pick(pipeline, out)
    _ground_truth_labels(out)
    defaults = DEFAULTS_FILE.read_bytes()
    dry = tune.tune(pipeline, out, dry_run=True, holdout_every=2)
    report = tune.tune(pipeline, out, holdout_every=2)
    assert {k: v for k, v in dry.items() if k not in ("dry_run", "written")} == {
        k: v for k, v in report.items() if k not in ("dry_run", "written")
    }
    assert DEFAULTS_FILE.read_bytes() == defaults
    args = yaml.safe_load(pipeline.read_text())["tasks"][0]["args"]
    task = ReduceTactile(**args)  # the written override loads in the real task
    for sensor in report["sensors"]:
        unit = task._config.for_unit(sensor["sensor_model"], sensor["sensor_id"])
        for key, change in sensor["changes"].items():
            section, name = key.split(".")
            assert getattr(getattr(unit, section), name) == change["to"]
        for part in ("contact", "slip"):
            after = sensor["metrics"]["train"]["after"][part]["f1"]
            before = sensor["metrics"]["train"]["before"][part]["f1"]
            if after is not None:
                assert after >= before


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
