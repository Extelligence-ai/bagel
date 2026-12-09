"""Pick short clips from your own recording into a labelling folder (beta).

Backs ``python -m bagel_mcp.tactile pick-clips``. Two passes over the log, through
the same readers and detector as the tactile reduce task:

1. The task's dry run (nothing written, calibrations created in memory) gives every
   frame's ``contact_score`` and the events the current thresholds detect.
2. Clips are chosen from that: presses, releases, candidate slips, the steepest rises
   in contact score (so touches the current thresholds miss are still offered), and
   some idle. Then a second pass writes each clip's frames as JPEG and measures, for
   every clip frame, the mean optical-flow magnitude inside the contact mask, exactly
   as the detector does in contact (it skips that while not in contact).

The folder is self-contained: ``index.html`` (the labelling page), ``clips.js`` and
``clips.json`` (manifest and per-frame numbers), ``clips/<id>/NNNN.jpg``. Tuning
reads only ``clips.json`` and the labels CSV (``bagel_mcp.tactile.tune``).
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import itertools
import json
import os
import pathlib
import shutil
import statistics
import time
from dataclasses import dataclass
from typing import Any

import cv2
import yaml

from bagel_mcp.pipeline.tasks.reduce.tactile import ReduceTactile
from bagel_mcp.tactile import events as ev
from bagel_mcp.tactile.analyze import TactileAnalysis
from bagel_mcp.tactile.calibration import calibration_store
from bagel_mcp.tactile.config import ModelConfig
from bagel_mcp.tactile.dryrun import DryRunCalibrationStore
from bagel_mcp.tactile.logs import TactileLog
from bagel_mcp.tactile.tune import (
    MANIFEST,
    TuneError,
    calibration_fingerprint,
    check_task_args,
    feature_settings,
    replay_blocker,
    tactile_task,
)
from bagel_mcp.tactile.vision import VisionDetector, preprocess

PAGE = pathlib.Path(__file__).with_name("label_page") / "index.html"
# Round-robin order of clip kinds; idle last so touches come first in a short budget.
KINDS = ("press", "slip", "release", "score_rise", "idle")


@dataclass(frozen=True)
class Clip:
    """A chosen clip: positions in one sensor's frame sequence, [start, stop)."""

    sensor_id: str
    kind: str
    start: int
    stop: int


CREATED_BY = "bagel_mcp.tactile pick-clips"
LEAD_IN_CLIPS = 2  # lead-in kept before each clip, in clip lengths
# Lead-in frames whose flow is stored too: the slip debounce's history (m_slip - 1
# frames matter; more than any configured m_slip).
LEAD_IN_FLOW_FRAMES = 16
# What pick-clips writes into a folder (labels*.csv: the user's labels, kept aside).
OWN_ENTRIES = {MANIFEST, "clips.js", "index.html", "labels.js", "clips"}


def _relative(path: pathlib.Path, folder: pathlib.Path) -> str:
    return os.path.relpath(path, folder.resolve())


def _protected(path: pathlib.Path) -> str | None:
    """Why ``path`` must never be replaced, or None."""
    here, home = pathlib.Path.cwd().resolve(), pathlib.Path.home().resolve()
    if path == pathlib.Path(path.anchor):
        return "the filesystem root"
    if path == home or path in home.parents:
        return "your home directory (or above it)"
    if path == here or path in here.parents:
        return "the current directory (or above it)"
    if (path / ".git").exists():
        return "a git checkout"
    return None


def prepare_out(out: pathlib.Path, *, force: bool) -> None:  # noqa: C901 -- one refusal per case
    """Make ``out`` ready: absent or empty, or (with ``force``) a folder pick-clips made.

    ``force`` never deletes a folder wholesale. It only replaces a folder whose
    ``clips.json`` says pick-clips created it and that holds nothing but what
    pick-clips writes plus label CSVs; it removes pick-clips' own entries and moves
    any ``labels*.csv`` aside (they belong to the old clips), never deletes them.
    """
    if not out.exists():
        return
    if not out.is_dir():
        raise TuneError(f"{out} exists and is not a folder")
    entries = sorted(p.name for p in out.iterdir())
    if not entries:
        return
    if not force:
        raise TuneError(f"{out} is not empty; pass --force to replace a previous pick-clips folder")
    resolved = out.resolve()
    reason = _protected(resolved)
    if reason:
        raise TuneError(f"refusing to replace {out}: it is {reason}")
    try:
        made_by = json.loads((out / MANIFEST).read_text(encoding="utf-8")).get("created_by")
    except (OSError, ValueError):
        made_by = None
    if made_by != CREATED_BY:
        raise TuneError(
            f"refusing to replace {out}: it has no {MANIFEST} written by pick-clips; "
            "choose an empty or new --out"
        )
    foreign = [n for n in entries if n not in OWN_ENTRIES and not _is_labels(n)]
    if foreign:
        raise TuneError(
            f"refusing to replace {out}: it holds files pick-clips did not write ({foreign})"
        )
    stamp = time.strftime("%Y%m%dT%H%M%S")
    for name in entries:
        path = out / name
        if _is_labels(name):
            path.rename(out / f"replaced-{stamp}-{name}")
        elif path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def _is_labels(name: str) -> bool:
    return name.endswith(".csv") and ("labels" in name)


def _version() -> str | None:
    """Bagel's version; None where it runs from source without dist metadata (images)."""
    try:
        return importlib.metadata.version("bagel-mcp")
    except importlib.metadata.PackageNotFoundError:
        return None


def _window(center: int, length: int, total: int) -> tuple[int, int]:
    start = max(0, min(center - length // 3, total - length))
    return start, min(total, start + length)


def choose(  # noqa: PLR0913
    sensor_id: str,
    frames: list[dict],
    events: list[dict],
    length: int,
    count: int,
    times: list[int] | None = None,
) -> list[Clip]:
    """Pick up to ``count`` clips of ``length`` frames for one sensor, a clip length apart.

    Deterministic: candidates are ranked by strength, then by position. ``times`` are
    the frames' times on the clock the events are on (default: ``timestamp_ns``).
    """
    total = len(frames)
    if total == 0 or count <= 0:
        return []
    length = min(length, total)
    times = times or [f["timestamp_ns"] for f in frames]
    position = {t: i for i, t in enumerate(times)}
    candidates: dict[str, list[int]] = {k: [] for k in KINDS}
    for event in events:
        kind = {"contact": "press", "release": "release", "slip": "slip"}[event["event_type"]]
        index = position.get(event["t_start_ns"])
        if index is not None:
            candidates[kind].append(index)
    flows = sorted(
        ((f["flow_mag_mean"], i) for i, f in enumerate(frames) if f["flow_mag_mean"] is not None),
        key=lambda x: (-x[0], x[1]),
    )
    candidates["slip"] += [i for _, i in flows]
    scores = [f["contact_score"] for f in frames]
    rises = sorted(
        ((scores[i] - scores[i - 1], i) for i in range(1, total)), key=lambda x: (-x[0], x[1])
    )
    candidates["score_rise"] = [i for d, i in rises if d > 0]
    windows = sorted(
        (sum(scores[s : s + length]) / length, s)
        for s in range(0, total - length + 1, max(1, length // 4))
    )
    candidates["idle"] = [s + length // 3 for _, s in windows]

    chosen: list[Clip] = []
    cursors = dict.fromkeys(KINDS, 0)
    while len(chosen) < count and any(cursors[k] < len(candidates[k]) for k in KINDS):
        for kind in KINDS:
            while cursors[kind] < len(candidates[kind]):
                start, stop = _window(candidates[kind][cursors[kind]], length, total)
                cursors[kind] += 1
                # At least one clip length apart: neighbours of one touch would
                # otherwise straddle the train/test split.
                if all(stop + length <= c.start or start >= c.stop + length for c in chosen):
                    chosen.append(Clip(sensor_id, kind, start, stop))
                    break
            if len(chosen) >= count:
                break
    return sorted(chosen, key=lambda c: c.start)


def _flow_for_clips(
    task: ReduceTactile,
    log: TactileLog,
    sensors: dict,
    result: TactileAnalysis,
    wanted: dict[str, set[int]],
) -> dict[tuple[str, int], tuple[float | None, Any]]:
    """Second pass: (topic, frame_index) -> (flow in the contact mask, gray frame).

    The flow is the detector's own, inside the mask the detector scored the frame
    with, measured on every clip frame (the detector skips it out of contact). For a
    static reference with drift off that mask needs no state, so only clip frames are
    scored. Otherwise (time-local baseline, drift) the reference changes as the run
    goes, so the detector is run over every frame, exactly as in the first pass, and
    its mask is read back.
    """
    detectors: dict[str, VisionDetector] = {}
    stateful: dict[str, bool] = {}
    for topic, sensor in sensors.items():
        config = task._config.for_unit(sensor.sensor_model, sensor.sensor_id)
        detectors[topic] = VisionDetector(config, result.calibrations[sensor.sensor_id])
        stateful[topic] = replay_blocker(config) is not None
    cv2.setNumThreads(task._config.opencv_threads)
    out: dict[tuple[str, int], tuple[float | None, Any]] = {}
    for frame in log.iter_frames(sorted(wanted)):
        detector, topic = detectors[frame.topic], frame.topic
        wanted_here = frame.frame_index in wanted[topic]
        if stateful[topic]:
            previous = detector._previous
            measure = detector.update(frame.gray, ev.frame_time(frame, result.clock))
            if wanted_here:
                flow = measure.flow_mag_mean
                if flow is None and detector.last_mask is not None:
                    measured = detector._flow(frame.gray, detector.last_mask, previous)
                    flow = None if measured is None else measured[0]
                out[(topic, frame.frame_index)] = (
                    None if flow is None else round(flow, 5),
                    frame.gray,
                )
            continue
        if wanted_here:
            mask = detector.contact_mask(preprocess(frame.gray, detector.config))
            measured = detector._flow(frame.gray, mask)
            out[(topic, frame.frame_index)] = (
                None if measured is None else round(measured[0], 5),
                frame.gray,
            )
        detector._previous = frame.gray
    return out


def _analyze(task: ReduceTactile, store: DryRunCalibrationStore) -> tuple:
    """Run the task's dry-run analysis; a stale stored calibration is a TuneError."""
    try:
        return task.analyze(store)
    except ValueError as error:
        if "recalibrate: true" not in str(error):
            raise
        # The stored calibration was made with other settings. Tuning keeps the stored
        # one, so it has to be renewed by a real run first.
        raise TuneError(
            f"{error}. To pick clips: run the pipeline once with recalibrate: true (it "
            "stores a new calibration), then set recalibrate: false and pick again"
        ) from error


def pick_clips(  # noqa: PLR0913, PLR0915 -- check, pick, measure, write, in order
    pipeline_file: pathlib.Path,
    out: pathlib.Path,
    *,
    count: int = 12,
    seconds: float = 4.0,
    sensor_ids: list[str] | None = None,
    force: bool = False,
) -> dict:
    """Write a labelling folder for the pipeline's camera tactile sensors.

    Args:
        pipeline_file: A pipeline YAML with one ``reduce.tactile`` task: its ``path``,
            ``source_args`` and task args (sensor mapping, overrides) are used as is.
        out: The folder to write (must be empty or absent unless ``force``).
        count: Clips in total, shared between the sensors.
        seconds: Length of each clip.
        sensor_ids: Only these sensors (default: every mapped one).
        force: Replace an existing folder.

    """
    pipeline = yaml.safe_load(pipeline_file.read_text(encoding="utf-8"))
    args = tactile_task(pipeline, pipeline_file)["args"]
    check_task_args(args)
    prepare_out(out, force=force)
    task = ReduceTactile(**args)
    task.setup(path=pipeline["path"], **(pipeline.get("source_args") or {}))
    store = DryRunCalibrationStore(calibration_store().root)
    log, sensors, result = _analyze(task, store)
    if sensor_ids:
        unknown = sorted(set(sensor_ids) - {s.sensor_id for s in sensors.values()})
        if unknown:
            raise TuneError(f"--sensor-id {unknown} not mapped in {pipeline_file}")
        sensors = {t: s for t, s in sensors.items() if s.sensor_id in sensor_ids}

    rows = result.frames.to_pylist()
    events = result.events.to_pylist()
    per_sensor = max(1, count // max(1, len(sensors)))
    plan: list[tuple[Clip, list[dict], float]] = []
    for topic in sorted(sensors):
        sid = sensors[topic].sensor_id
        frames = sorted((r for r in rows if r["sensor_id"] == sid), key=lambda r: r["frame_index"])
        times = [ev.clock_time(result, f) for f in frames]
        gaps = [b - a for a, b in itertools.pairwise(times)]
        fps = 1e9 / statistics.median(gaps) if gaps and statistics.median(gaps) > 0 else 30.0
        mine = [e for e in events if e["sensor_id"] == sid]
        length = max(2, round(seconds * fps))
        for clip in choose(sid, frames, mine, length, per_sensor, times):
            plan.append((clip, frames, fps))

    wanted: dict[str, set[int]] = {t: set() for t in sensors}
    by_id = {s.sensor_id: t for t, s in sensors.items()}
    for clip, frames, _ in plan:
        first = max(0, clip.start - LEAD_IN_FLOW_FRAMES)
        wanted[by_id[clip.sensor_id]] |= {f["frame_index"] for f in frames[first : clip.stop]}
    measured = _flow_for_clips(task, log, sensors, result, wanted)

    out.mkdir(parents=True, exist_ok=True)
    manifest_clips = []
    for number, (clip, frames, fps) in enumerate(plan, start=1):
        clip_id = f"c{number:02d}"
        topic = by_id[clip.sensor_id]
        folder = out / "clips" / clip_id
        folder.mkdir(parents=True)
        part = frames[clip.start : clip.stop]
        flow = []
        for i, row in enumerate(part):
            value, gray = measured[(topic, row["frame_index"])]
            flow.append(value)
            cv2.imwrite(str(folder / f"{i:04d}.jpg"), gray, [cv2.IMWRITE_JPEG_QUALITY, 90])
        manifest_clips.append(
            {
                "id": clip_id,
                "sensor_id": clip.sensor_id,
                "topic": topic,
                "picked_as": clip.kind,
                "first_frame_index": part[0]["frame_index"],
                "n_frames": len(part),
                "fps": round(fps, 3),
                "timestamps_ns": [r["timestamp_ns"] for r in part],
                "contact_score": [round(r["contact_score"], 6) for r in part],
                # Scores of the frames just before the clip: they settle the contact
                # state the detector is in when the clip starts (see tune.replay).
                "lead_in_scores": [
                    round(r["contact_score"], 6)
                    for r in frames[max(0, clip.start - LEAD_IN_CLIPS * len(part)) : clip.start]
                ],
                "flow": flow,
                # Flow of the last lead-in frames, for the slip debounce's history.
                "lead_in_flow": [
                    measured[(topic, r["frame_index"])][0]
                    for r in frames[max(0, clip.start - LEAD_IN_FLOW_FRAMES) : clip.start]
                ],
                "contact_state_now": [bool(r["contact_state"]) for r in part],
                "slip_flag_now": [bool(r["slip_flag"]) for r in part],
            }
        )

    sensor_info = {}
    for topic, sensor in sorted(sensors.items()):
        unit: ModelConfig = task._config.for_unit(sensor.sensor_model, sensor.sensor_id)
        blocker = replay_blocker(unit)
        sensor_info[sensor.sensor_id] = {
            # Clips can be picked and labelled for any unit; tune needs a static,
            # drift-off unit (see tune.replay_blocker).
            "tunable": blocker is None,
            "not_tunable_because": blocker,
            "sensor_model": sensor.sensor_model,
            "topic": topic,
            "feature_settings": feature_settings(unit),
            "calibration": "reused" if sensor.sensor_id in store.reused else "in_memory",
            # tune checks the stored calibration is still this one.
            "calibration_id": calibration_fingerprint(result.calibrations[sensor.sensor_id]),
            "thresholds_now": {
                "on_thresh": unit.contact.on_thresh,
                "off_thresh": unit.contact.off_thresh,
                "slip_thresh": unit.slip.slip_thresh,
            },
        }
    manifest = {
        "beta": True,
        "bagel_version": _version(),
        "created_by": CREATED_BY,
        # Relative to this folder, so the folder can be moved or shared as a whole.
        "pipeline": _relative(pipeline_file.resolve(), out),
        "log": _relative(pathlib.Path(pipeline["path"]).expanduser().resolve(), out),
        "sensors": sensor_info,
        "clips": manifest_clips,
    }
    # Identifies this clip set (recording, clips and their content): the labelling page
    # keys its saved labels by it, so a re-picked folder never inherits old labels.
    manifest["dataset_id"] = hashlib.sha256(
        json.dumps([manifest["log"], manifest_clips], sort_keys=True).encode()
    ).hexdigest()[:24]
    (out / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    (out / "clips.js").write_text(
        "window.TACTILE_CLIPS = " + json.dumps(manifest) + ";\n", encoding="utf-8"
    )
    shutil.copy(PAGE, out / "index.html")
    shutil.copy(PAGE.with_name("labels.js"), out / "labels.js")
    return {
        "beta": True,
        "folder": str(out),
        "open": str(out / "index.html"),
        "clips": [
            {
                "id": c["id"],
                "sensor_id": c["sensor_id"],
                "picked_as": c["picked_as"],
                "first_frame_index": c["first_frame_index"],
                "n_frames": c["n_frames"],
            }
            for c in manifest_clips
        ],
        "sensors": {
            sid: {k: v for k, v in i.items() if k != "feature_settings"}
            for sid, i in sensor_info.items()
        },
    }
