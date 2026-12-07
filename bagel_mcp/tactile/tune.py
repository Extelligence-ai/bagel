"""Tune a camera sensor's contact and slip thresholds on your own labelled clips (beta).

Thresholds depend on the gel, the lighting and the unit, so they are tuned per
``sensor_id`` from a few labels on the user's own recordings, never from labels
shipped with Bagel. The flow:

1. ``python -m bagel_mcp.tactile pick-clips`` writes a labelling folder: short clips
   (JPEG frames) and, per frame, the detector's ``contact_score`` and the mean flow
   magnitude inside the contact mask (``clips.json``).
2. The user labels them in the folder's ``index.html`` and saves a CSV.
3. ``python -m bagel_mcp.tactile tune`` (this module) replays the contact hysteresis
   and the slip run filter on those per-frame numbers for a grid of thresholds,
   picks the best on part of the clips, reports precision and recall on the rest,
   and writes the values as a per-``sensor_id`` override in the pipeline file.

Nothing here needs OpenCV or the recording: the per-frame numbers were computed by
the picker, and only the thresholds that act after them are tuned (``on_thresh``,
``off_thresh``, ``slip_thresh``). Every other setting (``k_sigma``, the calibration,
optical flow) must be unchanged since the clips were picked; ``tune`` checks.
Deterministic: same clips, labels and config give the same values. The bundled
``defaults.yaml`` is never written.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import itertools
import json
import math
import pathlib
from dataclasses import dataclass, field
from typing import Any

import yaml

from bagel_mcp.tactile.config import ModelConfig, TactileConfig
from bagel_mcp.tactile.events import RunFilter, _runs, hysteresis

TASK = "bagel_mcp.pipeline.tasks.reduce.tactile"
MANIFEST = "clips.json"
LABEL_KINDS = ("contact", "slip", "no_contact", "no_slip")
CSV_COLUMNS = (
    "clip_id",
    "sensor_id",
    "label",
    "start_frame",
    "end_frame",
    "start_frame_index",
    "end_frame_index",
    "labeller",
    "provenance",
)
# Settings the per-frame numbers depend on. The tuned keys and the run lengths act
# after them (in the replay), so changing those does not invalidate the clips.
REPLAYED = {
    "contact": {"on_thresh", "off_thresh", "m_on", "m_off"},
    "slip": {"slip_thresh", "m_slip"},
}
OFF_RATIOS = (0.25, 0.5, 0.75, 1.0)  # off_thresh candidates, as a fraction of on_thresh
MAX_CANDIDATES = 64


class TuneError(ValueError):
    """The clips, labels or pipeline can't be tuned as given (message says why)."""


def feature_settings(config: ModelConfig) -> str:
    """Fingerprint of every setting the picked per-frame numbers depend on."""
    block = config.model_dump()
    for section, keys in REPLAYED.items():
        for key in keys:
            block[section].pop(key, None)
    return hashlib.sha256(json.dumps(block, sort_keys=True).encode()).hexdigest()[:16]


# ---- labels ---------------------------------------------------------------------


@dataclass
class ClipLabels:
    """One clip's labels, frames relative to the clip (inclusive segments)."""

    contact: list[tuple[int, int]] = field(default_factory=list)
    slip: list[tuple[int, int]] = field(default_factory=list)
    no_contact: bool = False
    no_slip: bool = False

    @property
    def has_contact_truth(self) -> bool:
        """Contact is labelled: touches marked, or the clip marked as no contact."""
        return bool(self.contact) or self.no_contact

    @property
    def has_slip_truth(self) -> bool:
        """Slip is labelled: slips marked, or no slip (no contact implies no slip)."""
        return bool(self.slip) or self.no_slip or self.no_contact


def _int(value: str, row: int, column: str) -> int:
    try:
        return int(value)
    except ValueError as error:
        raise TuneError(f"labels row {row}: {column} {value!r} is not a frame number") from error


def read_labels(  # noqa: C901 -- one check per malformed-row case
    path: pathlib.Path, clips: dict[str, dict]
) -> dict[str, ClipLabels]:
    """Parse the labelling page's CSV, checked against the clip manifest.

    Rows: ``contact`` / ``slip`` with ``start_frame`` and ``end_frame`` (clip-relative,
    inclusive), or ``no_contact`` / ``no_slip`` for the whole clip.
    """
    labels: dict[str, ClipLabels] = {}
    with open(path, newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        missing = {"clip_id", "label", "start_frame", "end_frame"} - set(reader.fieldnames or [])
        if missing:
            raise TuneError(f"{path} is missing column(s) {sorted(missing)}")
        for number, row in enumerate(reader, start=2):
            clip_id, kind = (row["clip_id"] or "").strip(), (row["label"] or "").strip()
            if clip_id not in clips:
                raise TuneError(f"labels row {number}: unknown clip_id {clip_id!r}")
            if kind not in LABEL_KINDS:
                raise TuneError(f"labels row {number}: label {kind!r} is not one of {LABEL_KINDS}")
            sensor_id = (row.get("sensor_id") or "").strip()
            if sensor_id and sensor_id != clips[clip_id]["sensor_id"]:
                raise TuneError(
                    f"labels row {number}: clip {clip_id} is sensor "
                    f"{clips[clip_id]['sensor_id']!r}, not {sensor_id!r}"
                )
            clip = labels.setdefault(clip_id, ClipLabels())
            if kind in ("no_contact", "no_slip"):
                setattr(clip, kind, True)
                continue
            start = _int(row["start_frame"], number, "start_frame")
            end = _int(row["end_frame"], number, "end_frame")
            n = clips[clip_id]["n_frames"]
            if not 0 <= start <= end < n:
                raise TuneError(
                    f"labels row {number}: {kind} {start}-{end} is outside clip {clip_id} "
                    f"(frames 0-{n - 1}) or ends before it starts"
                )
            getattr(clip, kind).append((start, end))
    for clip_id, clip in labels.items():
        if clip.no_contact and (clip.contact or clip.slip):
            raise TuneError(f"clip {clip_id} is labelled both no_contact and with touches/slips")
        if clip.no_slip and clip.slip:
            raise TuneError(f"clip {clip_id} is labelled both no_slip and with slips")
    return labels


# ---- replay and metrics ---------------------------------------------------------


@dataclass(frozen=True)
class Thresholds:
    """The tuned values (the run lengths come from the config, unchanged)."""

    on_thresh: float
    off_thresh: float
    slip_thresh: float


@dataclass
class Example:
    """One labelled clip with its per-frame numbers."""

    clip_id: str
    scores: list[float]
    flow: list[float | None]
    labels: ClipLabels


def replay(example: Example, t: Thresholds, config: ModelConfig) -> tuple[list[bool], list[bool]]:
    """Contact state and slip flag per frame, as ``VisionDetector`` would set them.

    The clip is replayed from a fresh state machine, so the first ``m_on`` frames of a
    clip that opens mid-touch read as no contact; metrics skip them.
    """
    c = config.contact
    state = hysteresis(example.scores, t.on_thresh, t.off_thresh, c.m_on, c.m_off)
    run = RunFilter(config.slip.m_slip)
    slip = [
        run.update(s and f is not None and f > t.slip_thresh)
        for s, f in zip(state, example.flow, strict=True)
    ]
    return state, slip


@dataclass
class Counts:
    """Precision/recall counts (frames for contact, segments for slip)."""

    tp: int = 0
    fp: int = 0
    fn: int = 0
    # Slip only: predicted runs that hit a labelled slip (precision side).
    hit_runs: int = 0
    runs: int = 0

    def add(self, other: Counts) -> None:
        """Accumulate."""
        self.tp += other.tp
        self.fp += other.fp
        self.fn += other.fn
        self.hit_runs += other.hit_runs
        self.runs += other.runs


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def contact_metrics(examples: list[Example], t: Thresholds, config: ModelConfig) -> dict:
    """Frame-level precision and recall of contact over contact-labelled clips."""
    counts = Counts()
    warmup = config.contact.m_on
    for ex in examples:
        if not ex.labels.has_contact_truth:
            continue
        state, _ = replay(ex, t, config)
        truth = _mask(len(state), ex.labels.contact)
        for i in range(warmup, len(state)):
            counts.tp += state[i] and truth[i]
            counts.fp += state[i] and not truth[i]
            counts.fn += truth[i] and not state[i]
    return _summary(
        _ratio(counts.tp, counts.tp + counts.fp), _ratio(counts.tp, counts.tp + counts.fn)
    )


def slip_metrics(
    examples: list[Example], t: Thresholds, config: ModelConfig, tolerance: int
) -> dict:
    """Segment-level precision and recall of slip over slip-labelled clips.

    A detected slip run counts if it overlaps a labelled slip (widened by ``tolerance``
    frames); a labelled slip is found if any run overlaps it.
    """
    counts = Counts()
    for ex in examples:
        if not ex.labels.has_slip_truth:
            continue
        _, slip = replay(ex, t, config)
        runs = _runs(slip)
        wide = [(a - tolerance, b + tolerance) for a, b in ex.labels.slip]
        counts.runs += len(runs)
        counts.hit_runs += sum(any(_overlap(r, w) for w in wide) for r in runs)
        found = sum(any(_overlap(r, w) for r in runs) for w in wide)
        counts.tp += found
        counts.fn += len(wide) - found
    precision = _ratio(counts.hit_runs, counts.runs)
    if precision is None and counts.tp + counts.fn:
        precision = 1.0  # nothing detected: no false alarms (recall says the rest)
    return _summary(precision, _ratio(counts.tp, counts.tp + counts.fn))


def _summary(precision: float | None, recall: float | None) -> dict:
    f1 = None
    if precision is not None and recall is not None:
        f1 = 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)
    return {
        "precision": None if precision is None else round(precision, 4),
        "recall": None if recall is None else round(recall, 4),
        "f1": None if f1 is None else round(f1, 4),
    }


def _mask(n: int, segments: list[tuple[int, int]]) -> list[bool]:
    mask = [False] * n
    for a, b in segments:
        for i in range(a, b + 1):
            mask[i] = True
    return mask


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


# ---- search ---------------------------------------------------------------------


def _candidates(values: list[float], current: float, low: float, high: float) -> list[float]:
    """Thresholds midway between observed values (at most MAX_CANDIDATES), plus current."""
    distinct = sorted({round(v, 6) for v in values if low < v <= high})
    mids = [(a + b) / 2 for a, b in itertools.pairwise(distinct)]
    if len(mids) > MAX_CANDIDATES:
        step = (len(mids) - 1) / (MAX_CANDIDATES - 1)
        mids = [mids[round(i * step)] for i in range(MAX_CANDIDATES)]
    return sorted({_round(v) for v in mids if low < v <= high} | {current})


def _round(value: float) -> float:
    """Four significant digits: values a person can read back in YAML."""
    return float(f"{value:.4g}")


def _closeness(value: float, current: float) -> float:
    return abs(math.log(max(value, 1e-12) / max(current, 1e-12)))


def tune_contact(examples: list[Example], config: ModelConfig) -> tuple[float, float]:
    """Best (on_thresh, off_thresh) by contact F1; ties go to the values nearest today's."""
    c = config.contact
    scores = [s for ex in examples if ex.labels.has_contact_truth for s in ex.scores]
    best: tuple | None = None
    for on in _candidates(scores, c.on_thresh, 0.0, 1.0):
        for off in sorted(
            {_round(on * r) for r in OFF_RATIOS} | ({c.off_thresh} if c.off_thresh <= on else set())
        ):
            t = Thresholds(on, off, config.slip.slip_thresh)
            f1 = contact_metrics(examples, t, config)["f1"] or 0.0
            key = (-f1, _closeness(on, c.on_thresh), _closeness(off, c.off_thresh), on, off)
            if best is None or key < best[0]:
                best = (key, on, off)
    assert best is not None  # noqa: S101 -- the current values are always a candidate
    return best[1], best[2]


def tune_slip(
    examples: list[Example], on: float, off: float, config: ModelConfig, tolerance: int
) -> float:
    """Best slip_thresh (with the tuned contact) by slip F1; ties go to the nearest."""
    current = config.slip.slip_thresh
    flows = []
    for ex in examples:
        if ex.labels.has_slip_truth:
            state, _ = replay(ex, Thresholds(on, off, current), config)
            flows += [f for s, f in zip(state, ex.flow, strict=True) if s and f is not None]
    best: tuple | None = None
    for value in _candidates(flows, current, 0.0, math.inf):
        f1 = slip_metrics(examples, Thresholds(on, off, value), config, tolerance)["f1"] or 0.0
        key = (-f1, _closeness(value, current), value)
        if best is None or key < best[0]:
            best = (key, value)
    assert best is not None  # noqa: S101
    return best[1]


def split(clip_ids: list[str], holdout_every: int) -> tuple[list[str], list[str]]:
    """Deterministic split: every ``holdout_every``-th clip (by id) is held out."""
    ordered = sorted(clip_ids)
    held = [c for i, c in enumerate(ordered) if i % holdout_every == holdout_every - 1]
    return [c for c in ordered if c not in held], held


@dataclass
class SensorResult:
    """What tuning one sensor found."""

    sensor_id: str
    sensor_model: str
    before: Thresholds
    after: Thresholds
    tuned: list[str]
    skipped: dict[str, str]
    train_clips: list[str]
    test_clips: list[str]
    metrics: dict


def tune_sensor(  # noqa: PLR0913
    sensor_id: str,
    sensor_model: str,
    examples: list[Example],
    config: ModelConfig,
    holdout_every: int,
    tolerance: int,
) -> SensorResult:
    """Tune one sensor on its train clips and score before/after on the held-out ones."""
    train_ids, test_ids = split([e.clip_id for e in examples], holdout_every)
    train = [e for e in examples if e.clip_id in train_ids]
    test = [e for e in examples if e.clip_id in test_ids]
    before = Thresholds(
        config.contact.on_thresh, config.contact.off_thresh, config.slip.slip_thresh
    )
    on, off, slip = before.on_thresh, before.off_thresh, before.slip_thresh
    tuned, skipped = [], {}

    touches = sum(len(e.labels.contact) for e in train if e.labels.has_contact_truth)
    if touches:
        on, off = tune_contact(train, config)
        tuned += ["contact.on_thresh", "contact.off_thresh"]
    else:
        skipped["contact"] = "no labelled touch in the training clips"
    slips = sum(len(e.labels.slip) for e in train)
    if slips:
        slip = tune_slip(train, on, off, config, tolerance)
        tuned.append("slip.slip_thresh")
    else:
        skipped["slip"] = "no labelled slip in the training clips"
    after = Thresholds(on, off, slip)

    def scores(t: Thresholds, part: list[Example]) -> dict:
        return {
            "contact": contact_metrics(part, t, config),
            "slip": slip_metrics(part, t, config, tolerance),
        }

    metrics = {
        "train": {"before": scores(before, train), "after": scores(after, train)},
        "test": {"before": scores(before, test), "after": scores(after, test)},
    }
    return SensorResult(
        sensor_id, sensor_model, before, after, tuned, skipped, train_ids, test_ids, metrics
    )


# ---- pipeline file --------------------------------------------------------------


def load_manifest(folder: pathlib.Path) -> dict:
    """Read the picker's ``clips.json``."""
    path = folder / MANIFEST
    if not path.is_file():
        raise TuneError(f"{path} not found: run `python -m bagel_mcp.tactile pick-clips` first")
    return json.loads(path.read_text(encoding="utf-8"))


def tactile_task(pipeline: dict, pipeline_file: object) -> dict:
    """Return the pipeline's camera tactile task (the one tuning reads and writes)."""
    tasks = [t for t in pipeline.get("tasks") or [] if t.get("module") == TASK]
    if len(tasks) != 1:
        raise TuneError(f"{pipeline_file} must have exactly one {TASK} task, found {len(tasks)}")
    tasks[0].setdefault("args", {})
    return tasks[0]


def merged_overrides(args: dict, results: list[SensorResult]) -> dict[str, dict[str, Any]]:
    """Return the task's ``overrides`` with each changed value set under its sensor_id.

    A value tuning left as it was is not written (the override stays minimal).
    """
    overrides = copy.deepcopy(args.get("overrides") or {})
    for r in results:
        for name in ("on_thresh", "off_thresh", "slip_thresh"):
            value = getattr(r.after, name)
            if value != getattr(r.before, name):
                section = "slip" if name == "slip_thresh" else "contact"
                overrides.setdefault(r.sensor_id, {}).setdefault(section, {})[name] = value
    return overrides


def summary(report: dict) -> str:
    """Render the report as a few lines: what changed, and the held-out scores."""

    def pr(m: dict) -> str:
        if m["precision"] is None and m["recall"] is None:
            return "n/a"
        p = "-" if m["precision"] is None else f"{m['precision']:.2f}"
        r = "-" if m["recall"] is None else f"{m['recall']:.2f}"
        return f"P {p} R {r}"

    lines = ["Tactile tune (BETA): per-sensor overrides from your labels"]
    for s in report["sensors"]:
        lines.append(f"{s['sensor_id']} ({s['sensor_model']}): train {', '.join(s['train_clips'])}"
                     f"; held out {', '.join(s['test_clips'])}")  # fmt: skip
        for key, change in s["changes"].items():
            lines.append(f"  {key}: {change['from']} -> {change['to']}")
        if not s["changes"]:
            lines.append("  no change (the current values score best)")
        for part, why in s["skipped"].items():
            lines.append(f"  {part} not tuned: {why}")
        test = s["metrics"]["test"]
        for kind in ("contact", "slip"):
            before, after = pr(test["before"][kind]), pr(test["after"][kind])
            lines.append(f"  held-out {kind}: before {before}, after {after}")
    if not report["changed"]:
        lines.append("Nothing to write.")
    elif report["dry_run"]:
        lines.append(f"Dry run: {report['pipeline']} not written.")
    else:
        lines.append(f"Wrote overrides to {report['written'][0]} (backup {report['written'][1]}).")
    return "\n".join(lines)


def tune(  # noqa: PLR0913
    pipeline_file: pathlib.Path,
    folder: pathlib.Path,
    labels_file: pathlib.Path | None = None,
    *,
    dry_run: bool = False,
    holdout_every: int = 3,
    tolerance: int = 3,
) -> dict:
    """Tune every labelled sensor and (unless ``dry_run``) write the overrides.

    Returns a report: per sensor, the values before and after, what was tuned or
    skipped and why, the train/test clips and precision/recall before and after.
    """
    if holdout_every < 2:  # noqa: PLR2004
        raise TuneError("--holdout-every must be at least 2 (1 would hold out every clip)")
    manifest = load_manifest(folder)
    clips = {c["id"]: c for c in manifest["clips"]}
    labels = read_labels(labels_file or folder / "labels.csv", clips)
    text = pipeline_file.read_text(encoding="utf-8")
    pipeline = yaml.safe_load(text)
    task = tactile_task(pipeline, pipeline_file)
    args = task["args"]
    config = TactileConfig.load(
        model_overrides=args.get("model_overrides"), overrides=args.get("overrides")
    )

    results = []
    for sensor_id, info in sorted(manifest["sensors"].items()):
        examples = [
            Example(cid, clips[cid]["contact_score"], clips[cid]["flow"], lab)
            for cid, lab in sorted(labels.items())
            if clips[cid]["sensor_id"] == sensor_id
        ]
        if not examples:
            continue
        unit = config.for_unit(info["sensor_model"], sensor_id)
        if not isinstance(unit, ModelConfig):
            raise TuneError(f"{sensor_id} is a taxel sensor; tuning is camera-only for now")
        if feature_settings(unit) != info["feature_settings"]:
            raise TuneError(
                f"{sensor_id}: settings other than on_thresh/off_thresh/slip_thresh/m_* "
                "changed since the clips were picked (e.g. k_sigma, calibration, flow); "
                "pick the clips again"
            )
        if len(examples) < holdout_every:
            raise TuneError(
                f"{sensor_id}: {len(examples)} labelled clip(s); label at least "
                f"{holdout_every} so some are held out for scoring"
            )
        results.append(
            tune_sensor(sensor_id, info["sensor_model"], examples, unit, holdout_every, tolerance)
        )
    if not results:
        raise TuneError("no labelled clips: label some in index.html and save the CSV first")

    overrides = merged_overrides(args, results)
    check = TactileConfig.load(model_overrides=args.get("model_overrides"), overrides=overrides)
    for r in results:
        check.for_unit(r.sensor_model, r.sensor_id)  # validates (e.g. off <= on)
    changed = overrides != (args.get("overrides") or {})
    written: list[str] = []
    if changed and not dry_run:
        backup = pipeline_file.with_name(pipeline_file.name + ".bak")
        backup.write_text(text, encoding="utf-8")
        args["overrides"] = overrides
        pipeline_file.write_text(yaml.safe_dump(pipeline, sort_keys=False), encoding="utf-8")
        written = [str(pipeline_file), str(backup)]
    return {
        "beta": True,
        "dry_run": dry_run,
        "pipeline": str(pipeline_file),
        "sensors": [_report(r) for r in results],
        "overrides": overrides,
        "changed": changed,
        "written": written,
    }


def _report(r: SensorResult) -> dict:
    changes = {}
    for name in ("on_thresh", "off_thresh", "slip_thresh"):
        a, b = getattr(r.before, name), getattr(r.after, name)
        if a != b:
            section = "slip" if name == "slip_thresh" else "contact"
            changes[f"{section}.{name}"] = {"from": a, "to": b}
    return {
        "sensor_id": r.sensor_id,
        "sensor_model": r.sensor_model,
        "changes": changes,
        "tuned": r.tuned,
        "skipped": r.skipped,
        "train_clips": r.train_clips,
        "test_clips": r.test_clips,
        "metrics": r.metrics,
    }
