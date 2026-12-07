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
import datetime
import hashlib
import itertools
import json
import math
import os
import pathlib
import shutil
import tempfile
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import yaml

from bagel_mcp.tactile.calibration import Calibration, CalibrationStore
from bagel_mcp.tactile.config import ModelConfig, TactileConfig
from bagel_mcp.tactile.events import Hysteresis, RunFilter, _runs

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
_MISSING = object()  # a lead-in frame whose flow wasn't stored
# Guards against tuning on too little: a part (contact or slip) is tuned only with
# enough labelled segments on both sides of the split, and written only when its
# held-out F1 beats today's by at least the margin.
MIN_CLIPS = 6
MIN_TRAIN_SEGMENTS = 3
MIN_TEST_SEGMENTS = 2
MIN_GAIN = 0.02


class TuneError(ValueError):
    """The clips, labels or pipeline can't be tuned as given (message says why)."""


RUNBOOK = "doc/runbooks/tactile_sensors.md (step 6)"


def replay_blocker(config: ModelConfig) -> str | None:
    """Why stored per-frame numbers can't be replayed for this unit, or None.

    The replay is exact only for the static reference with drift off: with drift the
    reference is updated on frames below ``off_thresh``, and a time-local baseline
    re-references, restores and gates the score by the contact state, so the scores a
    real run produces depend on the thresholds being tuned.
    """
    baseline = getattr(config, "baseline", None)
    if baseline is not None and getattr(baseline, "mode", None) == "time_local":
        return (
            "baseline.mode is time_local: its reference and gated score depend on the "
            "contact state, so thresholds can't be tuned from stored scores"
        )
    if config.drift.enabled:
        return (
            "drift.enabled is true: the drift update depends on off_thresh, so thresholds "
            "can't be tuned from stored scores"
        )
    return None


def check_task_args(args: dict) -> None:
    """Refuse task arguments whose calibration tuned thresholds can't rely on.

    With ``recalibrate: true`` every run builds a new reference from its own log, so
    the clips (and thresholds tuned on them) describe a calibration no later run
    uses. ``recalibrate`` is a task argument; inside a per-unit override it would
    only fail config validation, so say where it belongs.
    """
    if args.get("recalibrate"):
        raise TuneError(
            "the tactile task has recalibrate: true, so every run builds its own "
            "calibration and tuned thresholds would not carry over. Run the pipeline "
            "once with recalibrate: true to store a fresh calibration, then set "
            f"recalibrate: false (keep the stored one) and pick and tune; see {RUNBOOK}"
        )
    for sensor_id, unit in sorted((args.get("overrides") or {}).items()):
        if isinstance(unit, dict) and "recalibrate" in unit:
            raise TuneError(
                f"overrides.{sensor_id}.recalibrate: recalibrate is a task argument, not a "
                "per-unit override; remove it (tuning needs recalibrate: false)"
            )


def check_replayable(config: ModelConfig, sensor_id: str) -> None:
    """Refuse a unit whose per-frame numbers depend on the thresholds being tuned."""
    reason = replay_blocker(config)
    if reason:
        raise TuneError(
            f"{sensor_id}: {reason}. Tune it with baseline.mode static and drift off for "
            f"this unit, or tune it by hand; see {RUNBOOK}"
        )


def calibration_fingerprint(calibration: Calibration) -> str:
    """Identify a calibration by its arrays (the reference and per-pixel noise)."""
    digest = hashlib.sha256()
    for array in (calibration.reference, calibration.noise_sigma):
        contiguous = np.ascontiguousarray(array)
        digest.update(f"{contiguous.dtype}{contiguous.shape}".encode())
        digest.update(contiguous.tobytes())
    return digest.hexdigest()[:16]


def check_calibration(sensor_id: str, info: dict, store: CalibrationStore) -> str:
    """Refuse clips measured against a calibration other than the stored one.

    Returns a note for the report. Production runs load the stored calibration; if
    it changed since the clips were picked (``recalibrate: true`` on another log),
    the clips' scores no longer describe what the detector will see.
    """
    expected = info.get("calibration_id")
    if expected is None:
        raise TuneError(
            f"{sensor_id}: the clips predate calibration fingerprints; pick the clips again"
        )
    stored = store.read(sensor_id)
    if stored is None:
        return (
            "no calibration stored yet: the next run calibrates from its own log; the "
            "clips were measured against the one built from the picked log"
        )
    if calibration_fingerprint(stored) != expected:
        raise TuneError(
            f"{sensor_id}: the stored calibration is not the one the clips were measured "
            f"against (recalibrated since picking?); pick the clips again, see {RUNBOOK}"
        )
    return "matches the stored calibration"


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


def _cell(value: str | None) -> str:
    """Return a CSV cell without the apostrophe the page prefixes to formula-like text."""
    text = (value or "").strip()
    return text[1:] if text[:1] == "'" and text[1:2] in ("=", "+", "-", "@") else text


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
            clip_id, kind = _cell(row["clip_id"]), _cell(row["label"])
            if clip_id not in clips:
                raise TuneError(f"labels row {number}: unknown clip_id {clip_id!r}")
            if kind not in LABEL_KINDS:
                raise TuneError(f"labels row {number}: label {kind!r} is not one of {LABEL_KINDS}")
            sensor_id = _cell(row.get("sensor_id"))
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
    start: int = 0  # first frame_index of the clip on its topic (for the split)
    lead_in: list[float] = field(default_factory=list)  # scores just before the clip
    # Flow of the last lead-in frames (aligned to the end of ``lead_in``; None where
    # no flow was measured), for the slip debounce's history.
    lead_in_flow: list[float | None] = field(default_factory=list)


def _states(scores: list[float], t: Thresholds, config: ModelConfig, start: tuple) -> list[bool]:
    c = config.contact
    machine = Hysteresis(t.on_thresh, t.off_thresh, c.m_on, c.m_off)
    machine.state, machine._run = start
    return [machine.update(score) for score in scores]


def replay(
    example: Example, t: Thresholds, config: ModelConfig
) -> tuple[list[bool], list[bool], list[bool], list[bool]]:
    """Contact state, slip flag, contact known and slip known per clip frame.

    The detector's state when a clip begins depends on frames before it, so the
    hysteresis is replayed over the stored lead-in plus the clip from every state it
    could be in (idle or in contact, with any partial run). Where all of them agree,
    the contact state is the one the detector has whatever came before ("known").
    A clip that opens mid-touch with scores between ``off_thresh`` and ``on_thresh``
    stays unknown until the scores settle it.

    The slip debounce (``m_slip`` frames over ``slip_thresh`` in contact) has history
    too: a slip already running when the clip starts is flagged from its first frame.
    It is replayed over the lead-in's stored flow as well, twice: once taking every
    frame whose condition can't be told (flow not stored, or contact unknown) as
    true, once as false. Where both agree the slip flag is known; only known frames
    are scored.
    """
    c = config.contact
    scores = [*example.lead_in, *example.scores]
    starts = [(False, 0), (False, c.m_on - 1), (True, 0), (True, c.m_off - 1)]
    runs = [_states(scores, t, config, start) for start in starts]
    lead = len(example.lead_in)
    stored = list(example.lead_in_flow[-lead:]) if lead else []
    flows = [_MISSING] * (lead - len(stored)) + stored + list(example.flow)
    high, low = RunFilter(config.slip.m_slip), RunFilter(config.slip.m_slip)
    state, slip, known, slip_known = [], [], [], []
    for i, flow in enumerate(flows):
        states = {r[i] for r in runs}
        over = None if flow is _MISSING else (flow is not None and flow > t.slip_thresh)
        surely = states == {True} and over is True
        maybe = True in states and over is not False
        hi, lo = high.update(maybe), low.update(surely)
        if i >= lead:
            settled = len(states) == 1
            known.append(settled)
            state.append(settled and runs[0][i])
            slip_known.append(hi == lo)
            slip.append(lo)
    return state, slip, known, slip_known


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


def _joint_known(
    ex: Example,
    t: Thresholds,
    config: ModelConfig,
    common: tuple[Thresholds, ...],
    index: int = 2,
) -> list[bool]:
    """Frames whose state is known under ``t`` and every threshold set in ``common``.

    Two threshold sets are compared on the same frames: otherwise a candidate whose
    wider band leaves more frames unknown could "improve" by dropping mistakes.
    """
    known = replay(ex, t, config)[index]
    for other in common:
        theirs = replay(ex, other, config)[index]
        known = [a and b for a, b in zip(known, theirs, strict=True)]
    return known


def unknown_frames(
    examples: list[Example], config: ModelConfig, thresholds: tuple[Thresholds, ...]
) -> tuple[int, int]:
    """Count contact-labelled frames left out of a comparison: (excluded, total).

    A frame is left out when its state isn't settled under every set in ``thresholds``.
    """
    excluded = total = 0
    for ex in examples:
        if ex.labels.has_contact_truth and thresholds:
            known = _joint_known(ex, thresholds[0], config, thresholds[1:])
            excluded += known.count(False)
            total += len(known)
    return excluded, total


def contact_metrics(
    examples: list[Example],
    t: Thresholds,
    config: ModelConfig,
    common: tuple[Thresholds, ...] = (),
) -> dict:
    """Frame-level precision and recall of contact over contact-labelled clips.

    Only frames whose state is known under ``t`` and every set in ``common`` count.
    """
    counts = Counts()
    for ex in examples:
        if not ex.labels.has_contact_truth:
            continue
        state = replay(ex, t, config)[0]
        known = _joint_known(ex, t, config, common)
        truth = _mask(len(state), ex.labels.contact)
        for i in range(len(state)):
            if not known[i]:
                continue  # the state here depends on frames before the clip
            counts.tp += state[i] and truth[i]
            counts.fp += state[i] and not truth[i]
            counts.fn += truth[i] and not state[i]
    return _summary(
        _ratio(counts.tp, counts.tp + counts.fp), _ratio(counts.tp, counts.tp + counts.fn)
    )


def slip_metrics(
    examples: list[Example],
    t: Thresholds,
    config: ModelConfig,
    tolerance: int,
    common: tuple[Thresholds, ...] = (),
) -> dict:
    """Segment-level precision and recall of slip over slip-labelled clips.

    A detected slip run counts if it overlaps a labelled slip (widened by ``tolerance``
    frames); a labelled slip is found if any run overlaps it.
    """
    counts = Counts()
    for ex in examples:
        if not ex.labels.has_slip_truth:
            continue
        slip = replay(ex, t, config)[1]
        known = _joint_known(ex, t, config, common, index=3)  # slip flag settled
        runs = _runs([f and k for f, k in zip(slip, known, strict=True)])
        # A labelled slip whose frames are all of unknown state can't be judged.
        scored = [(a, b) for a, b in ex.labels.slip if any(known[a : b + 1])]
        wide = [(a - tolerance, b + tolerance) for a, b in scored]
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
    if recall == 0:  # labelled positives, none found (precision may be undefined): F1 is 0
        f1 = 0.0
    elif precision is not None and recall is not None:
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
    """Return candidate thresholds: today's, midpoints and two boundary values.

    Midpoints between observed values (at most MAX_CANDIDATES), plus one just below
    the smallest positive value and one above the largest. Observed zeros count (an
    idle score of 0 next to a touch at 0.005 must give a threshold between them); a
    candidate itself must lie in (low, high].
    """
    distinct = sorted({round(v, 6) for v in values if low <= v <= high})
    mids = [(a + b) / 2 for a, b in itertools.pairwise(distinct)]
    if len(mids) > MAX_CANDIDATES:
        step = (len(mids) - 1) / (MAX_CANDIDATES - 1)
        mids = [mids[round(i * step)] for i in range(MAX_CANDIDATES)]
    if distinct:
        positive = [v for v in distinct if v > 0]
        if positive:
            mids += [positive[0] / 2, distinct[-1] * 1.5]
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
            today = Thresholds(c.on_thresh, c.off_thresh, config.slip.slip_thresh)
            f1 = contact_metrics(examples, t, config, (today,))["f1"] or 0.0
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
            state = replay(ex, Thresholds(on, off, current), config)[0]
            flows += [f for s, f in zip(state, ex.flow, strict=True) if s and f is not None]
    best: tuple | None = None
    for value in _candidates(flows, current, 0.0, math.inf):
        f1 = slip_metrics(examples, Thresholds(on, off, value), config, tolerance)["f1"] or 0.0
        key = (-f1, _closeness(value, current), value)
        if best is None or key < best[0]:
            best = (key, value)
    assert best is not None  # noqa: S101
    return best[1]


def split(examples: list[Example], holdout_every: int) -> tuple[list[str], list[str]]:
    """Deterministic split by groups of clips adjacent in time.

    Clips closer than one clip length to each other (on one sensor) form a group, so a
    press clip and the release clip of the same touch stay on the same side. Groups
    are ordered by time; every ``holdout_every``-th group is held out.
    """
    ordered = sorted(examples, key=lambda e: (e.start, e.clip_id))
    groups: list[list[Example]] = []
    stop = None
    for ex in ordered:
        length = len(ex.scores)
        if stop is None or ex.start - stop >= length:
            groups.append([])
        groups[-1].append(ex)
        stop = ex.start + length if stop is None else max(stop, ex.start + length)
    train, test = [], []
    for i, group in enumerate(groups):
        side = test if i % holdout_every == holdout_every - 1 else train
        side += [e.clip_id for e in group]
    return sorted(train), sorted(test)


@dataclass
class SensorResult:
    """What tuning one sensor found, and what is accepted for writing."""

    sensor_id: str
    sensor_model: str
    before: Thresholds
    after: Thresholds  # accepted values (today's where a part was not accepted)
    proposed: Thresholds  # best on the training clips, accepted or not
    decisions: dict[str, str]  # part -> why it was written or kept
    train_clips: list[str]
    test_clips: list[str]
    metrics: dict


def _segments(examples: list[Example], kind: str) -> int:
    return sum(len(getattr(e.labels, kind)) for e in examples)


def _f1(  # noqa: PLR0913
    examples: list[Example],
    t: Thresholds,
    config: ModelConfig,
    part: str,
    tol: int,
    common: tuple[Thresholds, ...] = (),
) -> float | None:
    if part == "contact":
        return contact_metrics(examples, t, config, common)["f1"]
    return slip_metrics(examples, t, config, tol, common)["f1"]


def _decide(  # noqa: PLR0913
    part: str,
    test: list[Example],
    before: Thresholds,
    candidate: Thresholds,
    config: ModelConfig,
    tolerance: int,
    min_gain: float,
) -> tuple[bool, str]:
    """Accept a part only when its held-out F1 beats today's by ``min_gain``."""
    if candidate == before:
        return False, "kept: the current values score best on the training clips"
    # Both on the same held-out frames: those whose state is known under both.
    old = _f1(test, before, config, part, tolerance, (candidate,))
    new = _f1(test, candidate, config, part, tolerance, (before,))
    excluded, total = unknown_frames(test, config, (before, candidate))
    note = f" ({excluded} of {total} labelled frames unsettled, excluded)" if excluded else ""
    if old is None or new is None:
        return False, "kept: no held-out score to compare" + note
    if new < old + min_gain:
        return False, (
            f"kept: held-out F1 {old:.2f} -> {new:.2f}, gain below {min_gain:.2f}" + note
        )
    return True, f"accepted: held-out F1 {old:.2f} -> {new:.2f}" + note


def tune_sensor(  # noqa: PLR0913
    sensor_id: str,
    sensor_model: str,
    examples: list[Example],
    config: ModelConfig,
    holdout_every: int,
    tolerance: int,
    *,
    min_train: int = MIN_TRAIN_SEGMENTS,
    min_test: int = MIN_TEST_SEGMENTS,
    min_gain: float = MIN_GAIN,
) -> SensorResult:
    """Tune one sensor on its train clips; accept each part only if held-out improves.

    Contact first; slip is then tuned and judged with the accepted contact values.
    """
    train_ids, test_ids = split(examples, holdout_every)
    train = [e for e in examples if e.clip_id in train_ids]
    test = [e for e in examples if e.clip_id in test_ids]
    before = Thresholds(
        config.contact.on_thresh, config.contact.off_thresh, config.slip.slip_thresh
    )
    accepted, proposed, decisions = before, before, {}

    def enough(kind: str) -> str | None:
        have = (_segments(train, kind), _segments(test, kind))
        if have[0] >= min_train and have[1] >= min_test:
            return None
        return (
            f"not tuned: {have[0]} labelled {kind}(s) in training and {have[1]} held out; "
            f"need {min_train} and {min_test} (label more clips, or pick more with --count)"
        )

    shortfall = enough("contact")
    if shortfall:
        decisions["contact"] = shortfall
    else:
        on, off = tune_contact(train, config)
        proposed = Thresholds(on, off, before.slip_thresh)
        ok, why = _decide("contact", test, before, proposed, config, tolerance, min_gain)
        decisions["contact"] = why
        if ok:
            accepted = proposed

    shortfall = enough("slip")
    if shortfall:
        decisions["slip"] = shortfall
    else:
        base = Thresholds(accepted.on_thresh, accepted.off_thresh, before.slip_thresh)
        value = tune_slip(train, base.on_thresh, base.off_thresh, config, tolerance)
        candidate = Thresholds(base.on_thresh, base.off_thresh, value)
        proposed = Thresholds(proposed.on_thresh, proposed.off_thresh, value)
        ok, why = _decide("slip", test, base, candidate, config, tolerance, min_gain)
        decisions["slip"] = why
        if ok:
            accepted = candidate

    # Every reported score is over the same frames: known under all three sets.
    every = (before, proposed, accepted)

    def scores(t: Thresholds, part: list[Example]) -> dict:
        return {
            "contact": contact_metrics(part, t, config, every),
            "slip": slip_metrics(part, t, config, tolerance, every),
        }

    excluded, total = unknown_frames(test, config, every)
    metrics = {
        "train": {"before": scores(before, train), "proposed": scores(proposed, train)},
        "test": {
            "before": scores(before, test),
            "proposed": scores(proposed, test),
            "after": scores(accepted, test),
            "unsettled_frames_excluded": excluded,
            "labelled_frames": total,
        },
    }
    return SensorResult(
        sensor_id,
        sensor_model,
        before,
        accepted,
        proposed,
        decisions,
        train_ids,
        test_ids,
        metrics,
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
    """Return the task's ``overrides`` with each accepted, changed value set.

    A value tuning left as it was, or did not accept, is not written.
    """
    overrides = copy.deepcopy(args.get("overrides") or {})
    for r in results:
        for name in ("on_thresh", "off_thresh", "slip_thresh"):
            value = getattr(r.after, name)
            if value != getattr(r.before, name):
                section = "slip" if name == "slip_thresh" else "contact"
                overrides.setdefault(r.sensor_id, {}).setdefault(section, {})[name] = value
    return overrides


def _metric_text(m: dict) -> str:
    if m["precision"] is None and m["recall"] is None:
        return "n/a"
    p = "-" if m["precision"] is None else f"{m['precision']:.2f}"
    r = "-" if m["recall"] is None else f"{m['recall']:.2f}"
    f = "-" if m["f1"] is None else f"{m['f1']:.2f}"
    return f"P {p} R {r} F1 {f}"


def summary(report: dict) -> str:
    """Render the report: held-out comparison, decisions and what was written."""
    lines = ["Tactile tune (BETA): per-sensor overrides from your labels"]
    for s in report["sensors"]:
        lines.append(f"{s['sensor_id']} ({s['sensor_model']}): train {', '.join(s['train_clips'])}"
                     f"; held out {', '.join(s['test_clips'])}")  # fmt: skip
        if s.get("calibration"):
            lines.append(f"  calibration: {s['calibration']}")
        test = s["metrics"]["test"]
        if test.get("unsettled_frames_excluded"):
            lines.append(
                f"  {test['unsettled_frames_excluded']} of {test['labelled_frames']} held-out "
                "labelled frames excluded: their contact state depends on frames before the clip"
            )
        for part in ("contact", "slip"):
            lines.append(
                f"  {part}: held-out today {_metric_text(test['before'][part])}, "
                f"proposed {_metric_text(test['proposed'][part])}"
            )
            lines.append(f"    {s['decisions'][part]}")
        for key, change in s["proposed"].items():
            if key not in s["changes"]:
                lines.append(f"    proposed, not written: {key} {change['from']} -> {change['to']}")
        for key, change in s["changes"].items():
            lines.append(f"  {key}: {change['from']} -> {change['to']}")
    if not report["changed"]:
        lines.append("Nothing to write.")
    elif report["dry_run"]:
        lines.append(f"Dry run: {report['pipeline']} not written.")
    else:
        lines.append(f"Wrote overrides to {report['written'][0]} (backup {report['written'][1]}).")
    return "\n".join(lines)


def _backup_path(pipeline_file: pathlib.Path) -> pathlib.Path:
    """``<file>.bak`` the first time; a timestamped one after, so none is overwritten."""
    first = pipeline_file.with_name(pipeline_file.name + ".bak")
    if not first.exists():
        return first
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return pipeline_file.with_name(f"{pipeline_file.name}.{stamp}.bak")


def write_atomically(pipeline_file: pathlib.Path, original: str, text: str) -> pathlib.Path:
    """Back up ``original`` (never overwriting a backup), then replace the file atomically."""
    backup = _backup_path(pipeline_file)
    with open(backup, "x", encoding="utf-8") as stream:  # "x": never clobber a backup
        stream.write(original)
    fd, tmp = tempfile.mkstemp(prefix=f".{pipeline_file.name}.", dir=pipeline_file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        shutil.copymode(pipeline_file, tmp)
        os.replace(tmp, pipeline_file)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise
    return backup


def tune(  # noqa: C901, PLR0913
    pipeline_file: pathlib.Path,
    folder: pathlib.Path,
    labels_file: pathlib.Path | None = None,
    *,
    dry_run: bool = False,
    holdout_every: int = 3,
    tolerance: int = 3,
    min_gain: float = MIN_GAIN,
    min_clips: int = MIN_CLIPS,
    min_train: int = MIN_TRAIN_SEGMENTS,
    min_test: int = MIN_TEST_SEGMENTS,
    calibrations: CalibrationStore | None = None,
) -> dict:
    """Tune every labelled sensor and (unless ``dry_run``) write the accepted overrides.

    Returns a report: per sensor, the held-out scores of today's and the proposed
    values, the decision per part (written, or kept and why), the train/test clips,
    and what was written.
    """
    if holdout_every < 2:  # noqa: PLR2004
        raise TuneError("--holdout-every must be at least 2 (1 would hold out every clip)")
    if min_gain < 0:
        raise TuneError("--min-gain must not be negative")
    manifest = load_manifest(folder)
    clips = {c["id"]: c for c in manifest["clips"]}
    labels = read_labels(labels_file or folder / "labels.csv", clips)
    text = pipeline_file.read_text(encoding="utf-8")
    pipeline = yaml.safe_load(text)
    task = tactile_task(pipeline, pipeline_file)
    args = task["args"]
    check_task_args(args)
    config = TactileConfig.load(
        model_overrides=args.get("model_overrides"), overrides=args.get("overrides")
    )

    calibration_notes: dict[str, str] = {}
    results = []
    for sensor_id, info in sorted(manifest["sensors"].items()):
        examples = [
            Example(
                cid,
                clips[cid]["contact_score"],
                clips[cid]["flow"],
                lab,
                clips[cid].get("first_frame_index", 0),
                clips[cid].get("lead_in_scores", []),
                clips[cid].get("lead_in_flow", []),
            )
            for cid, lab in sorted(labels.items())
            if clips[cid]["sensor_id"] == sensor_id
        ]
        if not examples:
            continue
        unit = config.for_unit(info["sensor_model"], sensor_id)
        if not isinstance(unit, ModelConfig):
            raise TuneError(f"{sensor_id} is a taxel sensor; tuning is camera-only for now")
        check_replayable(unit, sensor_id)
        if calibrations is None:
            from bagel_mcp.tactile.calibration import calibration_store

            calibrations = calibration_store()
        calibration_notes[sensor_id] = check_calibration(sensor_id, info, calibrations)
        if feature_settings(unit) != info["feature_settings"]:
            raise TuneError(
                f"{sensor_id}: settings other than on_thresh/off_thresh/slip_thresh/m_* "
                "changed since the clips were picked (e.g. k_sigma, calibration, flow); "
                "pick the clips again"
            )
        if len(examples) < max(min_clips, holdout_every):
            raise TuneError(
                f"{sensor_id}: {len(examples)} labelled clip(s); label at least "
                f"{max(min_clips, holdout_every)} so there is enough to tune and to hold out"
            )
        _, held = split(examples, holdout_every)
        if not held:
            raise TuneError(
                f"{sensor_id}: the labelled clips form too few separate stretches of the "
                "recording to hold any out; label clips from more of the recording"
            )
        results.append(
            tune_sensor(
                sensor_id,
                info["sensor_model"],
                examples,
                unit,
                holdout_every,
                tolerance,
                min_train=min_train,
                min_test=min_test,
                min_gain=min_gain,
            )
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
        args["overrides"] = overrides
        backup = write_atomically(pipeline_file, text, yaml.safe_dump(pipeline, sort_keys=False))
        written = [str(pipeline_file), str(backup)]
    return {
        "beta": True,
        "dry_run": dry_run,
        "pipeline": str(pipeline_file),
        "sensors": [{**_report(r), "calibration": calibration_notes[r.sensor_id]} for r in results],
        "overrides": overrides,
        "changed": changed,
        "written": written,
    }


def _changes(before: Thresholds, after: Thresholds) -> dict:
    changes = {}
    for name in ("on_thresh", "off_thresh", "slip_thresh"):
        a, b = getattr(before, name), getattr(after, name)
        if a != b:
            section = "slip" if name == "slip_thresh" else "contact"
            changes[f"{section}.{name}"] = {"from": a, "to": b}
    return changes


def _report(r: SensorResult) -> dict:
    return {
        "sensor_id": r.sensor_id,
        "sensor_model": r.sensor_model,
        "changes": _changes(r.before, r.after),
        "proposed": _changes(r.before, r.proposed),
        "decisions": r.decisions,
        "train_clips": r.train_clips,
        "test_clips": r.test_clips,
        "metrics": r.metrics,
    }
