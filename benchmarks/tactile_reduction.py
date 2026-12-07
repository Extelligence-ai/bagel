"""Tactile reduction benchmark: what "keep contact and slip events, drop idle frames" saves.

One command, from a clean checkout:

    uv sync --extra tactile
    uv run --with gdown python benchmarks/tactile_reduction.py

It downloads the public datasets (YCB-Slide real logs, Touch and Go trials) into
``--data-dir``, converts each log to MCAP with the converters in ``examples/tactile``
(``sensor_msgs/Image`` rgb8), runs Bagel's tactile reduction on it, and writes
``benchmarks/results/tactile_reduction.{json,md}``. Scratch copies are kept
zstd-compressed and every byte size is measured by serializing the MCAP with the same
writer into a byte counter, so a 40 GB raw log never touches the disk.

Reported per dataset and sensor, always next to the idle fraction:
- idle fraction (detector: frames never in contact; Touch and Go also by its labels)
- frame reduction: 1 - kept / total
- byte reduction, raw: input vs reduced, both uncompressed MCAP
- byte reduction, zstd: both MCAP with zstd chunk compression, identical settings
- H.264 baseline: the full stream vs the kept frames, libx264 CRF 23 preset veryfast
- throughput (frames/s of analysis + reduced write) and the CPU model
- contact-event recall / precision where labels exist (Touch and Go)

Requires ``ffmpeg`` with libx264 on PATH for the H.264 baseline. Nothing here is
hand-tuned on the reported (test) split: see ``--split`` and NOTES.md.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import html
import importlib.util
import io
import itertools
import json
import pathlib
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field

import cv2
import numpy as np
from mcap.reader import make_reader
from mcap.writer import CompressionType, Writer

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bagel_mcp.pipeline import mcap_raw  # noqa: E402
from bagel_mcp.tactile.analyze import analyze  # noqa: E402
from bagel_mcp.tactile.calibration import CalibrationStore  # noqa: E402
from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics  # noqa: E402
from bagel_mcp.tactile.logs import McapLog  # noqa: E402

_EXAMPLES = REPO / "examples" / "tactile"


def _load(name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, _EXAMPLES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ycb = _load("convert_ycb_slide")
tag = _load("convert_touch_and_go")

# Dataset sources (identifiers recorded in the results).
YCB_REAL_FILES = {  # Google Drive file ids from github.com/rpl-cmu/YCB-Slide README
    "004_sugar_box": "1lgvUTAwj767dKUwIiEqlIpbkjvrfVVFq",
    "006_mustard_bottle": "10XQDN7hqMTly7x2AClYf1ewfvaEnBpTg",
}
TAG_ROOT_FOLDER = "1NDasyshDCL9aaQzxjn_-Q5MBURRT360B"  # touch-and-go.github.io download link
TAG_DATASET_FOLDER = "1rGvPowrIsnZYqCrTt0EIwpOgmJRL0IC_"  # its "dataset" subfolder
TAG_LABEL_FILE = "1YMK2HfyVzl9ptc5t-A7l2PP-fLhB47kp"  # label.txt

ENCODING_NOTE = "sensor_msgs/Image rgb8 (raw pixels), ROS 2 CDR"
SOURCE_NOTE = (
    "decoded from the datasets' lossy files (Touch and Go: H.264 gelsight.mp4; YCB-Slide: "
    "JPEG frames), not raw sensor output. Raw/zstd sizes are of the decoded pixels, and "
    "re-encoding content that was already H.264 flatters the H.264 baseline."
)
H264_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]


# ---- downloads ------------------------------------------------------------------


def _gdown() -> object:
    try:
        import gdown
    except ModuleNotFoundError:
        sys.exit("Downloads need gdown: uv run --with gdown python benchmarks/tactile_reduction.py")
    return gdown


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def drive_folder_entries(folder_id: str) -> dict[str, str]:
    """Name -> id of a public Drive folder's entries (Drive's embedded folder view)."""
    url = f"https://drive.google.com/embeddedfolderview?id={folder_id}"
    page = urllib.request.urlopen(url, timeout=60).read().decode("utf-8")  # noqa: S310
    pattern = re.compile(
        r'href="https://drive\.google\.com/(?:drive/folders|file/d)/([A-Za-z0-9_-]+)[^"]*"'
        r'.*?<div class="flip-entry-title">([^<]+)</div>',
        re.DOTALL,
    )
    return {html.unescape(name): entry for entry, name in pattern.findall(page)}


def fetch_ycb(data_dir: pathlib.Path, objects: list[str]) -> list[pathlib.Path]:
    """Download and unzip YCB-Slide real logs; return dataset_N directories."""
    root = data_dir / "ycb_slide" / "real"
    root.mkdir(parents=True, exist_ok=True)
    logs = []
    for name in objects:
        archive = root / f"{name}.zip"
        if not (root / name).exists():
            if not archive.exists():
                _gdown().download(id=YCB_REAL_FILES[name], output=str(archive), quiet=False)
            shutil.unpack_archive(archive, root)
        logs.extend(sorted((root / name).glob("dataset_*")))
    return logs


def fetch_tag(data_dir: pathlib.Path, n_trials: int) -> tuple[list[pathlib.Path], pathlib.Path]:
    """Download label.txt and an evenly spaced, deterministic sample of labelled trials."""
    root = data_dir / "touch_and_go"
    root.mkdir(parents=True, exist_ok=True)
    labels = root / "label.txt"
    if not labels.exists():
        _gdown().download(id=TAG_LABEL_FILE, output=str(labels), quiet=False)
    labelled = sorted({line.split("/", 1)[0] for line in labels.read_text().splitlines() if line})
    entries = drive_folder_entries(TAG_DATASET_FOLDER)
    available = [name for name in labelled if name in entries]
    step = max(1, len(available) // n_trials)
    chosen = available[::step][:n_trials]
    trials = []
    for name in chosen:
        trial = root / "trials" / name
        for attempt in range(3):  # Drive drops large downloads now and then
            if all((trial / f).exists() for f in ("gelsight.mp4", "time2.npy")):
                break
            try:
                _gdown().download_folder(id=entries[name], output=str(trial), quiet=True)
            except Exception as error:
                print(f"download of {name} failed (attempt {attempt + 1}): {error}")  # noqa: T201
                time.sleep(10)
        else:
            sys.exit(f"could not download Touch and Go trial {name}; rerun to resume")
        trials.append(trial)
    return trials, labels


# ---- measurement ----------------------------------------------------------------


class _ByteCounter(io.RawIOBase):
    """A write-only sink that only counts bytes (no disk for multi-GB rewrites)."""

    def __init__(self) -> None:
        self.size = 0

    def writable(self) -> bool:
        return True

    def write(self, data: bytes) -> int:
        self.size += len(data)
        return len(data)

    def tell(self) -> int:
        return self.size


def _mcap_bytes(records: object, compression: CompressionType) -> int:
    """Size of an MCAP of these raw records with the given chunk compression.

    The file is serialized exactly as it would be written (same writer, chunk size
    and compression), into a byte counter instead of onto disk.
    """
    stream = _ByteCounter()
    writer = Writer(stream, compression=compression)
    writer.start()
    schemas: dict[int, int] = {}
    channels: dict[int, int] = {}
    for schema, channel, message in records:
        if schema is not None and schema.id not in schemas:
            schemas[schema.id] = writer.register_schema(schema.name, schema.encoding, schema.data)
        if channel.id not in channels:
            channels[channel.id] = writer.register_channel(
                channel.topic,
                channel.message_encoding,
                schemas.get(schema.id, 0) if schema else 0,
                dict(channel.metadata),
            )
        writer.add_message(
            channels[channel.id], message.log_time, message.data, message.publish_time
        )
    writer.finish()
    return stream.size


def _h264_bytes(frames: Iterator[np.ndarray], fps: float, output: pathlib.Path) -> int | None:
    """Encode RGB frames with libx264 CRF 23 / veryfast; None for an empty stream."""
    first = next(frames, None)
    if first is None:
        return None
    height, width = first.shape[:2]
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", f"{fps:.3f}",
        "-i", "-", *H264_ARGS, str(output),
    ]  # fmt: skip
    process = subprocess.Popen(command, stdin=subprocess.PIPE)  # noqa: S603
    for frame in itertools.chain([first], frames):
        process.stdin.write(np.ascontiguousarray(frame).tobytes())
    process.stdin.close()
    if process.wait() != 0:
        raise RuntimeError("ffmpeg failed")
    return output.stat().st_size


def _rgb_frames(mcap_file: pathlib.Path, keep: set[int] | None) -> Iterator[np.ndarray]:
    """Decode the log's rgb8 frames (optionally only the kept frame indices)."""
    from mcap_ros2.decoder import DecoderFactory

    factory = DecoderFactory()
    with open(mcap_file, "rb") as stream:
        for index, (schema, channel, message) in enumerate(
            make_reader(stream).iter_messages(log_time_order=True)
        ):
            if keep is not None and index not in keep:
                continue
            msg = factory.decoder_for(channel.message_encoding, schema)(message.data)
            yield np.frombuffer(msg.data, np.uint8).reshape(msg.height, msg.width, 3)


@dataclass
class LogResult:
    """Per-log measurements."""

    dataset: str
    log: str
    split: str
    sensor_model: str
    width: int
    height: int
    fps: float
    frames_total: int
    frames_kept: int
    frames_in_contact: int
    contact_events: int
    slip_events: int
    raw_in: int
    raw_out: int
    zstd_in: int
    zstd_out: int
    h264_in: int
    h264_out: int | None
    analysis_seconds: float
    label_frames: int | None = None
    labelled_events: int | None = None
    labelled_events_detected: int | None = None
    detected_events_matching_labels: int | None = None
    contact_frames_in_labels: int | None = None  # frames both in contact and labelled
    detected_events_spanning_several_labels: int | None = None
    extra: dict = field(default_factory=dict)


def _label_runs(labels: pathlib.Path, trial: str) -> list[tuple[int, int]]:
    indices = sorted(
        int(line.split("/", 1)[1].split(".", 1)[0])
        for line in labels.read_text().splitlines()
        if line.startswith(f"{trial}/")
    )
    runs: list[tuple[int, int]] = []
    for i in indices:
        if runs and i == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], i)
        else:
            runs.append((i, i))
    return runs


def measure(  # noqa: PLR0913
    dataset: str,
    log_name: str,
    split: str,
    mcap_file: pathlib.Path,
    sensor_model: str,
    work: pathlib.Path,
    label_runs: list[tuple[int, int]] | None = None,
) -> LogResult:
    """Reduce one converted log and take every measurement."""
    files = [mcap_file]
    log = McapLog(files)
    sensors = resolve_topics(
        sorted(log.image_topics()),
        [SensorMapping(topic_regex=".*", sensor_model=sensor_model, sensor_id=f"{dataset}")],
    )
    store = CalibrationStore(work / "calibration")
    started = time.perf_counter()
    # Each log is calibrated on its own stream (no cross-log reuse): the units differ.
    result = analyze(log, sensors, TactileConfig.load(), store, recalibrate=True)
    raw_out = _mcap_bytes(log.records(sensors, result), CompressionType.NONE)
    elapsed = time.perf_counter() - started
    calibration = store.load(dataset)
    window = (
        (calibration.window_start_index, calibration.n_reference_frames)
        if calibration is not None and calibration.window_start_index is not None
        else None
    )

    raw_in = _mcap_bytes(mcap_raw.iter_raw_messages(files), CompressionType.NONE)
    zstd_in = _mcap_bytes(mcap_raw.iter_raw_messages(files), CompressionType.ZSTD)
    zstd_out = _mcap_bytes(log.records(sensors, result), CompressionType.ZSTD)

    frames = result.frames.to_pylist()
    stamps = [f["timestamp_ns"] for f in frames]
    fps = 1e9 / statistics.median(np.diff(stamps)) if len(stamps) > 1 else 30.0
    kept_index = {index for _, index in result.kept_frames}
    h264_in = _h264_bytes(_rgb_frames(mcap_file, None), fps, work / "in.mp4")
    h264_out = _h264_bytes(_rgb_frames(mcap_file, kept_index), fps, work / "out.mp4")

    events = result.events.to_pylist()
    contact = [e for e in events if e["event_type"] == "contact"]
    log = LogResult(
        dataset=dataset,
        log=log_name,
        split=split,
        sensor_model=sensor_model,
        width=frames[0]["width"],
        height=frames[0]["height"],
        fps=round(fps, 2),
        frames_total=len(frames),
        frames_kept=len(result.kept_frames),
        frames_in_contact=sum(f["contact_state"] for f in frames),
        contact_events=len(contact),
        slip_events=sum(e["event_type"] == "slip" for e in events),
        raw_in=raw_in,
        raw_out=raw_out,
        zstd_in=zstd_in,
        zstd_out=zstd_out,
        h264_in=h264_in,
        h264_out=h264_out,
        analysis_seconds=round(elapsed, 3),
    )
    if window is not None:
        log.extra["calibration_window"] = {"start_frame": window[0], "frames": window[1]}
    first_contact = next((i for i, f in enumerate(frames) if f["contact_state"]), None)
    log.extra["first_contact_frame"] = first_contact
    if label_runs is not None:
        # Only runs that start inside the measured frames count (long trials are capped).
        label_runs = [(a, min(b, len(frames) - 1)) for a, b in label_runs if a < len(frames)]
        # Event-level match: a labelled run is detected when any of its frames is in
        # contact; a detected contact event is correct when it overlaps a labelled run.
        state = [f["contact_state"] for f in frames]
        in_label = np.zeros(len(frames), bool)
        for start, end in label_runs:
            in_label[start : end + 1] = True
        log.label_frames = int(in_label.sum())
        log.labelled_events = len(label_runs)
        log.labelled_events_detected = sum(any(state[start : end + 1]) for start, end in label_runs)
        if window is not None:
            # Diagnostic for a touched reference: how many reference frames are labelled
            # touch frames (labels are not exhaustive, so 0 does not prove idle).
            start, count = window
            log.extra["calibration_window"]["labelled_touch_frames"] = int(
                in_label[start : start + count].sum()
            )
        log.extra["first_labelled_frame"] = label_runs[0][0] if label_runs else None
        index_of = {f["timestamp_ns"]: i for i, f in enumerate(frames)}
        log.detected_events_matching_labels = sum(
            bool(in_label[index_of[e["t_start_ns"]] : index_of[e["t_end_ns"]] + 1].any())
            for e in contact
        )
        # Frame level: contact frames inside labelled runs (precision and recall).
        log.contact_frames_in_labels = int((np.asarray(state, bool) & in_label).sum())
        # Detected events that cover more than one labelled run (merged touches).
        log.detected_events_spanning_several_labels = sum(
            sum(
                1
                for a, b in label_runs
                if a <= index_of[e["t_end_ns"]] and b >= index_of[e["t_start_ns"]]
            )
            > 1
            for e in contact
        )
    return log


# ---- reporting ------------------------------------------------------------------


def _ratio(out: float, inp: float) -> float:
    return round(1 - out / inp, 4) if inp else 0.0


def summarize(logs: list[LogResult]) -> list[dict]:
    """Per (dataset, sensor, split): sums over logs, ratios from the sums."""
    groups: dict[tuple[str, str, str], list[LogResult]] = {}
    for log in logs:
        groups.setdefault((log.dataset, log.sensor_model, log.split), []).append(log)
    rows = []
    for (dataset, sensor, split), members in sorted(groups.items()):
        total = sum(m.frames_total for m in members)
        row = {
            "dataset": dataset,
            "sensor_model": sensor,
            "split": split,
            "logs": len(members),
            "frames_total": total,
            "idle_fraction_detector": _ratio(sum(m.frames_in_contact for m in members), total),
            "frame_reduction": _ratio(sum(m.frames_kept for m in members), total),
            "raw_bytes_in": sum(m.raw_in for m in members),
            "raw_bytes_out": sum(m.raw_out for m in members),
            "raw_reduction": _ratio(
                sum(m.raw_out for m in members), sum(m.raw_in for m in members)
            ),
            "zstd_bytes_in": sum(m.zstd_in for m in members),
            "zstd_bytes_out": sum(m.zstd_out for m in members),
            "zstd_reduction": _ratio(
                sum(m.zstd_out for m in members), sum(m.zstd_in for m in members)
            ),
            "h264_bytes_full": sum(m.h264_in for m in members),
            "h264_bytes_kept": sum(m.h264_out or 0 for m in members),
            "h264_reduction": _ratio(
                sum(m.h264_out or 0 for m in members), sum(m.h264_in for m in members)
            ),
            "throughput_fps": round(total / sum(m.analysis_seconds for m in members), 1),
            "contact_events": sum(m.contact_events for m in members),
            "slip_events": sum(m.slip_events for m in members),
            "encoding": ENCODING_NOTE,
        }
        labelled = [m for m in members if m.labelled_events is not None]
        if labelled:
            n_label = sum(m.labelled_events for m in labelled)
            n_det = sum(m.contact_events for m in labelled)
            row["idle_fraction_labels"] = _ratio(sum(m.label_frames for m in labelled), total)
            row["contact_event_recall"] = (
                round(sum(m.labelled_events_detected for m in labelled) / n_label, 4)
                if n_label
                else None
            )
            row["contact_event_precision"] = (
                round(sum(m.detected_events_matching_labels for m in labelled) / n_det, 4)
                if n_det
                else None
            )
            row["labelled_events"] = n_label
            in_contact = sum(m.frames_in_contact for m in labelled)
            both = sum(m.contact_frames_in_labels for m in labelled)
            label_frames = sum(m.label_frames for m in labelled)
            row["frame_precision"] = round(both / in_contact, 4) if in_contact else None
            row["frame_recall"] = round(both / label_frames, 4) if label_frames else None
            row["detected_events_spanning_several_labels"] = sum(
                m.detected_events_spanning_several_labels for m in labelled
            )
            row["detected_events_outside_labels"] = n_det - sum(
                m.detected_events_matching_labels for m in labelled
            )
            # Recall/precision are degenerate when contact is on for most frames: a few
            # long events then "match" every labelled touch.
            idle_labels = row["idle_fraction_labels"]
            reasons = []
            if n_label and n_det / n_label < 1:
                reasons.append(f"{n_det} detected contact events for {n_label} labelled touches")
            if idle_labels and row["idle_fraction_detector"] < 0.5 * idle_labels:
                reasons.append(
                    f"detector idle {row['idle_fraction_detector']:.1%} vs label idle "
                    f"{idle_labels:.1%}"
                )
            row["recall_precision_degenerate"] = bool(reasons)
            row["recall_precision_degenerate_reasons"] = reasons
        rows.append(row)
    return rows


def _cpu() -> str:
    if sys.platform == "darwin":
        return subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"],  # noqa: S607
            capture_output=True, text=True, check=False,
        ).stdout.strip()  # fmt: skip
    for line in pathlib.Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return platform.processor()


def environment() -> dict:
    """Provenance recorded next to every number."""
    git = lambda *a: subprocess.run(  # noqa: E731, S603
        ["git", *a],  # noqa: S607
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    ffmpeg = subprocess.run(
        ["ffmpeg", "-version"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout.splitlines()
    return {
        "bagel_commit": git("rev-parse", "HEAD"),
        "bagel_tree_dirty": bool(
            git("status", "--porcelain", "--", "bagel_mcp", "benchmarks", "examples")
        ),
        "tree_bagel_mcp": git("rev-parse", "HEAD:bagel_mcp"),
        "tree_benchmarks": git("rev-parse", "HEAD:benchmarks"),
        "tree_examples": git("rev-parse", "HEAD:examples"),
        "source_pixels": SOURCE_NOTE,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "cpu": _cpu(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "opencv": cv2.__version__,
        "opencv_threads": TactileConfig.load().opencv_threads,
        "ffmpeg": ffmpeg[0] if ffmpeg else None,
        "h264": " ".join(H264_ARGS),
        "zstd": "MCAP chunk compression zstd, mcap writer defaults (chunk 1 MiB), both sides",
        "encoding": ENCODING_NOTE,
    }


def _mb(n: int) -> str:
    return f"{n / 1e6:,.1f} MB"


def markdown(rows: list[dict], env: dict, datasets: dict) -> str:
    """Render the committed markdown table."""
    lines = [
        "# Tactile reduction benchmark",
        "",
        "Generated by `benchmarks/tactile_reduction.py`; do not edit by hand.",
        f"Bagel commit `{env['bagel_commit']}`"
        + (" (with uncommitted changes)" if env["bagel_tree_dirty"] else "")
        + f", {env['generated_at']}, CPU: {env['cpu']}, OpenCV {env['opencv']}"
        f" ({env['opencv_threads']} thread).",
        f"Code trees: bagel_mcp `{env['tree_bagel_mcp']}`, benchmarks `{env['tree_benchmarks']}`, "
        f"examples `{env['tree_examples']}` (git tree hashes; they survive a squash merge).",
        f"Input encoding: {env['encoding']}. H.264: `{env['h264']}`. zstd: {env['zstd']}.",
        f"Source pixels: {SOURCE_NOTE}",
        *([f"**Run note:** {env['run_note']}"] if env.get("run_note") else []),
        "",
        "| Dataset | Sensor | Split | Logs | Frames | Idle (detector) | Idle (labels) "
        "| Frame red. | Raw MCAP in → out | Raw red. | zstd MCAP in → out | zstd red. "
        "| H.264 full → kept | H.264 red. | Recall | Precision | Frames/s |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: "
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    pct = lambda v: "n/a" if v is None else f"{100 * v:.1f} %"  # noqa: E731
    degenerate: list[str] = []
    for r in rows:
        mark = ""
        if r.get("recall_precision_degenerate"):
            mark = " ⚠"
            why = "; ".join(r["recall_precision_degenerate_reasons"])
            degenerate.append(
                f"⚠ {r['dataset']} ({r['split']}): recall/precision are degenerate, not "
                f"evidence of good detection: {why}."
            )
        lines.append(
            f"| {r['dataset']} | {r['sensor_model']} | {r['split']} | {r['logs']} "
            f"| {r['frames_total']:,} | {pct(r['idle_fraction_detector'])} "
            f"| {pct(r.get('idle_fraction_labels'))} | {pct(r['frame_reduction'])} "
            f"| {_mb(r['raw_bytes_in'])} → {_mb(r['raw_bytes_out'])} | {pct(r['raw_reduction'])} "
            f"| {_mb(r['zstd_bytes_in'])} → {_mb(r['zstd_bytes_out'])} "
            f"| {pct(r['zstd_reduction'])} "
            f"| {_mb(r['h264_bytes_full'])} → {_mb(r['h264_bytes_kept'])} "
            f"| {pct(r['h264_reduction'])} | {pct(r.get('contact_event_recall'))}{mark} "
            f"| {pct(r.get('contact_event_precision'))}{mark} | {r['throughput_fps']} |"
        )
    if degenerate:
        lines += ["", *degenerate]
    for r in rows:
        if r.get("frame_precision") is not None:
            lines += [
                "",
                f"{r['dataset']} ({r['split']}), against labels: {r['contact_events']} detected "
                f"contact events for {r['labelled_events']} labelled touches; "
                f"{r['detected_events_spanning_several_labels']} detected events span several "
                f"labelled touches and {r['detected_events_outside_labels']} overlap none. "
                f"Frame level: precision {pct(r['frame_precision'])}, "
                f"recall {pct(r['frame_recall'])}.",
            ]
    lines += ["", "Datasets:", ""]
    for name, meta in datasets.items():
        shown = {k: v for k, v in meta.items() if k != "file_sha256"}
        if "file_sha256" in meta:
            fingerprint = hashlib.sha256(
                json.dumps(meta["file_sha256"], sort_keys=True).encode()
            ).hexdigest()
            shown["files_fingerprint_sha256"] = fingerprint
            shown["files_hashed"] = len(meta["file_sha256"])
        lines.append(f"- **{name}**: {json.dumps(shown, sort_keys=True)}")
    lines.append("")
    lines.append(
        "Per-file sha256 of every downloaded input is in the JSON (`datasets.*.file_sha256`); "
        "the fingerprint is the sha256 of that map."
    )
    lines += [
        "",
        "Definitions: idle (detector) = frames never in contact_state; idle (labels) = "
        "frames outside the dataset's labelled touch runs. Frame/byte reductions are "
        "1 - out / in over all logs of the row. Recall = labelled touch runs with any "
        "frame in contact; precision = detected contact events overlapping a labelled "
        "run (unlabelled real touches count against it). Frames/s = analysis plus the "
        "reduced write, single process.",
        "",
    ]
    return "\n".join(lines)


def main() -> None:  # noqa: PLR0915 -- one linear CLI
    """CLI."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    default_data = pathlib.Path.home() / ".bagel" / "tactile-benchmark"
    parser.add_argument("--data-dir", type=pathlib.Path, default=default_data)
    parser.add_argument("--out", type=pathlib.Path, default=REPO / "benchmarks" / "results")
    parser.add_argument("--datasets", default="ycb_slide,touch_and_go")
    parser.add_argument("--ycb-objects", default=",".join(YCB_REAL_FILES))
    parser.add_argument("--tag-trials", type=int, default=16)
    parser.add_argument(
        "--max-trial-frames",
        type=int,
        default=6000,
        help="Measure at most this many frames of a Touch and Go trial (some run for tens of "
        "minutes); capped trials are marked in the results.",
    )
    parser.add_argument(
        "--split",
        default="test",
        choices=["test", "dev", "all", "holdout"],
        help="Touch and Go trials: every 4th sampled trial is 'dev' (for tuning), the rest "
        "'test' (reported). YCB-Slide is reported whole (nothing is tuned on it).",
    )
    parser.add_argument(
        "--holdout-trials",
        default="",
        help="With --split holdout: comma-separated Touch and Go trial names, already "
        "downloaded under --data-dir and in neither the dev nor the test sample. A clean "
        "check of the final code on trials no decision looked at.",
    )
    parser.add_argument(
        "--run-note",
        default=None,
        help="A sentence recorded at the top of the results (e.g. which run on the test "
        "split this is, and why it was repeated).",
    )
    args = parser.parse_args()
    if shutil.which("ffmpeg") is None:
        sys.exit("ffmpeg with libx264 is required for the H.264 baseline")
    wanted = set(args.datasets.split(","))
    logs: list[LogResult] = []
    datasets: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as tmp:
        work = pathlib.Path(tmp)
        if "ycb_slide" in wanted:
            objects = args.ycb_objects.split(",")
            dirs = fetch_ycb(args.data_dir, objects)
            datasets["ycb_slide"] = {
                "source": "github.com/rpl-cmu/YCB-Slide README (MIT), real logs",
                "drive_file_ids": {o: YCB_REAL_FILES[o] for o in objects},
                "logs": [f"{d.parent.name}/{d.name}" for d in dirs],
                "timestamps": "synthesized at the documented 30 Hz",
                "file_sha256": {
                    f"{o}.zip": _sha256(args.data_dir / "ycb_slide" / "real" / f"{o}.zip")
                    for o in objects
                    if (args.data_dir / "ycb_slide" / "real" / f"{o}.zip").exists()
                },
            }
            for d in dirs:
                mcap_file = work / "log.mcap"
                ycb.convert(
                    d, mcap_file, sim=False, start_ns=1_600_000_000_000_000_000,
                    compression=CompressionType.ZSTD,
                )  # fmt: skip
                logs.append(
                    measure(
                        "ycb_slide", f"{d.parent.name}/{d.name}", "all", mcap_file, "digit", work
                    )
                )
                print(json.dumps(asdict(logs[-1])))  # noqa: T201
        if "touch_and_go" in wanted:
            trials, labels = fetch_tag(args.data_dir, args.tag_trials)
            if args.split == "holdout":
                sampled = {t.name for t in trials}
                names = [n for n in args.holdout_trials.split(",") if n]
                if not names or sampled & set(names):
                    sys.exit("--holdout-trials must name trials outside the dev/test sample")
                trials = [args.data_dir / "touch_and_go" / "trials" / n for n in names]
            datasets["touch_and_go"] = {
                "source": "touch-and-go.github.io (CC BY 4.0)",
                "drive_folder_id": TAG_ROOT_FOLDER,
                "label_txt_sha256": _sha256(labels),
                "trials": {
                    t.name: "holdout"
                    if args.split == "holdout"
                    else ("dev" if i % 4 == 0 else "test")
                    for i, t in enumerate(trials)
                },
                "max_trial_frames": args.max_trial_frames,
                "sensor": "GelSight with printed markers (run with the gelsight_markers defaults)",
                "file_sha256": {
                    f"{t.name}/{f}": _sha256(t / f)
                    for t in trials
                    for f in ("gelsight.mp4", "time2.npy", "video.mp4")
                    if (t / f).exists()
                },
            }
            for i, trial in enumerate(trials):
                split = "holdout" if args.split == "holdout" else ("dev" if i % 4 == 0 else "test")
                if args.split not in ("all", split):
                    continue
                mcap_file = work / "log.mcap"
                n = tag.convert(
                    trial, mcap_file, max_frames=args.max_trial_frames,
                    compression=CompressionType.ZSTD,
                )  # fmt: skip
                capped = n < tag.frame_count(trial)
                logs.append(
                    measure(
                        "touch_and_go",
                        trial.name,
                        split,
                        mcap_file,
                        "gelsight_markers",
                        work,
                        label_runs=_label_runs(labels, trial.name),
                    )
                )
                logs[-1].extra["capped_at_frames"] = n if capped else None
                print(json.dumps(asdict(logs[-1])))  # noqa: T201

    env = environment()
    env["run_note"] = args.run_note
    rows = summarize(logs)
    args.out.mkdir(parents=True, exist_ok=True)
    suffix = "" if args.split == "test" else f".{args.split}"
    (args.out / f"tactile_reduction{suffix}.json").write_text(
        json.dumps(
            {
                "environment": env,
                "datasets": datasets,
                "summary": rows,
                "logs": [asdict(x) for x in logs],
            },
            indent=2,
        )
        + "\n"
    )
    (args.out / f"tactile_reduction{suffix}.md").write_text(markdown(rows, env, datasets))
    print(markdown(rows, env, datasets))  # noqa: T201


if __name__ == "__main__":
    main()
