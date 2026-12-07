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

import importlib.metadata
import itertools
import json
import pathlib
import shutil
import statistics
from dataclasses import dataclass
from typing import Any

import cv2
import yaml

from bagel_mcp.pipeline.tasks.reduce.tactile import ReduceTactile
from bagel_mcp.tactile.analyze import TactileAnalysis
from bagel_mcp.tactile.calibration import calibration_store
from bagel_mcp.tactile.config import ModelConfig
from bagel_mcp.tactile.dryrun import DryRunCalibrationStore
from bagel_mcp.tactile.logs import TactileLog
from bagel_mcp.tactile.tune import MANIFEST, TuneError, feature_settings, tactile_task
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


def _version() -> str | None:
    """Bagel's version; None where it runs from source without dist metadata (images)."""
    try:
        return importlib.metadata.version("bagel-mcp")
    except importlib.metadata.PackageNotFoundError:
        return None


def _window(center: int, length: int, total: int) -> tuple[int, int]:
    start = max(0, min(center - length // 3, total - length))
    return start, min(total, start + length)


def choose(
    sensor_id: str, frames: list[dict], events: list[dict], length: int, count: int
) -> list[Clip]:
    """Pick up to ``count`` non-overlapping clips of ``length`` frames for one sensor.

    Deterministic: candidates are ranked by strength, then by position.
    """
    total = len(frames)
    if total == 0 or count <= 0:
        return []
    length = min(length, total)
    position = {f["timestamp_ns"]: i for i, f in enumerate(frames)}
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
                if all(stop <= c.start or start >= c.stop for c in chosen):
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
    """Second pass: (topic, frame_index) -> (flow in the contact mask, gray frame)."""
    detectors: dict[str, VisionDetector] = {}
    for topic, sensor in sensors.items():
        config = task._config.for_unit(sensor.sensor_model, sensor.sensor_id)
        detectors[topic] = VisionDetector(config, result.calibrations[sensor.sensor_id])
    cv2.setNumThreads(task._config.opencv_threads)
    out: dict[tuple[str, int], tuple[float | None, Any]] = {}
    for frame in log.iter_frames(sorted(wanted)):
        detector = detectors[frame.topic]
        if frame.frame_index in wanted[frame.topic]:
            mask = detector.contact_mask(preprocess(frame.gray, detector.config))
            measured = detector._flow(frame.gray, mask)
            out[(frame.topic, frame.frame_index)] = (
                None if measured is None else round(measured[0], 5),
                frame.gray,
            )
        detector._previous = frame.gray
    return out


def pick_clips(  # noqa: C901, PLR0913 -- pick, measure, write, in order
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
    if out.exists() and any(out.iterdir()):
        if not force:
            raise TuneError(f"{out} is not empty; pass --force to replace it")
        shutil.rmtree(out)
    task = ReduceTactile(**args)
    task.setup(path=pipeline["path"], **(pipeline.get("source_args") or {}))
    store = DryRunCalibrationStore(calibration_store().root)
    log, sensors, result = task.analyze(store)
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
        gaps = [b["timestamp_ns"] - a["timestamp_ns"] for a, b in itertools.pairwise(frames)]
        fps = 1e9 / statistics.median(gaps) if gaps and statistics.median(gaps) > 0 else 30.0
        mine = [e for e in events if e["sensor_id"] == sid]
        for clip in choose(sid, frames, mine, max(2, round(seconds * fps)), per_sensor):
            plan.append((clip, frames, fps))

    wanted: dict[str, set[int]] = {t: set() for t in sensors}
    by_id = {s.sensor_id: t for t, s in sensors.items()}
    for clip, frames, _ in plan:
        wanted[by_id[clip.sensor_id]] |= {f["frame_index"] for f in frames[clip.start : clip.stop]}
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
                "flow": flow,
                "contact_state_now": [bool(r["contact_state"]) for r in part],
                "slip_flag_now": [bool(r["slip_flag"]) for r in part],
            }
        )

    sensor_info = {}
    for topic, sensor in sorted(sensors.items()):
        unit: ModelConfig = task._config.for_unit(sensor.sensor_model, sensor.sensor_id)
        sensor_info[sensor.sensor_id] = {
            "sensor_model": sensor.sensor_model,
            "topic": topic,
            "feature_settings": feature_settings(unit),
            "calibration": "reused" if sensor.sensor_id in store.reused else "in_memory",
            "thresholds_now": {
                "on_thresh": unit.contact.on_thresh,
                "off_thresh": unit.contact.off_thresh,
                "slip_thresh": unit.slip.slip_thresh,
            },
        }
    manifest = {
        "beta": True,
        "bagel_version": _version(),
        "pipeline": str(pipeline_file.resolve()),
        "log": str(pipeline["path"]),
        "sensors": sensor_info,
        "clips": manifest_clips,
    }
    (out / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    (out / "clips.js").write_text(
        "window.TACTILE_CLIPS = " + json.dumps(manifest) + ";\n", encoding="utf-8"
    )
    shutil.copy(PAGE, out / "index.html")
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
