"""Tactile helpers for setting up your own sensor (beta).

uv run python -m bagel_mcp.tactile topics <log>
List the log's image topics (candidate tactile cameras): type, frame count,
resolution, encoding and rate, read from the data. Image topics in encodings
Bagel can't read as a gel image (e.g. 32FC1 depth) are listed as unsupported.
uv run python -m bagel_mcp.tactile preview <pipeline.yaml>
Dry-run the pipeline's tactile reduce task (what preview_pipeline(tactile=...)
reports): per sensor frames kept/dropped, events, idle fraction, calibration
reused or created. Writes nothing.

Tune on your own data (BETA, camera sensors only for now): thresholds depend on the
gel, the lighting and the unit, so tune them from a few labels on your recordings.
uv run python -m bagel_mcp.tactile pick-clips <pipeline.yaml> --out <folder>
Pick short clips (presses, releases, candidate slips, idle) from the pipeline's log
into a self-contained labelling folder; open <folder>/index.html, label, save
labels.csv into the folder.
uv run python -m bagel_mcp.tactile tune <pipeline.yaml> <folder> [--dry-run]
Tune contact.on_thresh / off_thresh and slip.slip_thresh per sensor_id on part of
the labelled clips, compare them with today's on the held-out rest, and write only
the parts that beat today's there (by --min-gain) as per-sensor_id `overrides` in
the pipeline file. Needs at least 6 labelled clips per sensor and, per part, 3
labelled touches/slips for training and 2 held out. The file is replaced
atomically and the previous one kept as a backup (never overwritten; YAML comments
are not preserved). Never changes Bagel's bundled defaults.
"""

from __future__ import annotations

import argparse
import itertools
import json
import pathlib
import statistics
import sys

import yaml

from bagel_mcp.source.context import SourceContext
from bagel_mcp.tactile.images import UnsupportedTactileImageError
from bagel_mcp.tactile.logs import open_log

TASK = "bagel_mcp.pipeline.tasks.reduce.tactile"


def _rate_hz(frames: list) -> float | None:
    """Median frame rate from header stamps, else from log times; None when unknown.

    Header stamps that repeat (a driver that stamps a batch once, or never updates the
    stamp) give a median gap of zero; the log times then say how often frames arrived.
    """
    stamp_gaps = [b.timestamp_ns - a.timestamp_ns for a, b in itertools.pairwise(frames)]
    if stamp_gaps and statistics.median(stamp_gaps) > 0:
        return round(1e9 / statistics.median(stamp_gaps), 2)
    log_gaps = [
        b.log_time_ns - a.log_time_ns
        for a, b in itertools.pairwise(frames)
        if b.log_time_ns > a.log_time_ns
    ]
    return round(1e9 / statistics.median(log_gaps), 2) if log_gaps else None


def topics(path: str) -> list[dict]:
    """Describe every image topic from its first frames."""
    log = open_log(SourceContext.build(path, {}).factory.build())
    rows = []
    for topic, type_name in sorted(log.image_topics().items()):
        count = log.message_count(topic)
        try:
            first = list(itertools.islice(log.iter_frames([topic]), 30))
        except UnsupportedTactileImageError as error:
            # Another camera (e.g. a 32FC1 depth image) must not block onboarding:
            # report it and keep going. It can't be a tactile topic as recorded.
            rows.append(
                {
                    "topic": topic,
                    "type": type_name,
                    "frames": count,
                    "supported": False,
                    "reason": str(error),
                }
            )
            continue
        rows.append(
            {
                "topic": topic,
                "type": type_name,
                "frames": count,
                "width": first[0].width if first else None,
                "height": first[0].height if first else None,
                "encoding": first[0].encoding if first else None,
                "rate_hz": _rate_hz(first),
                "supported": True,
            }
        )
    return rows


def preview(pipeline_file: str) -> dict:
    """Dry-run the tactile task of a pipeline file."""
    from bagel_mcp.tactile.preview import preview_tactile  # needs the tactile extra

    config = yaml.safe_load(open(pipeline_file, encoding="utf-8"))
    tasks = [t for t in config.get("tasks", []) if t.get("module") == TASK]
    if not tasks:
        raise SystemExit(f"{pipeline_file} has no {TASK} task")
    return preview_tactile(config["path"], tasks[0].get("args", {}), config.get("source_args"))


def pick_clips(args: argparse.Namespace) -> dict:
    """Write a labelling folder (beta)."""
    from bagel_mcp.tactile.clips import pick_clips as pick  # needs the tactile extra

    return pick(
        pathlib.Path(args.pipeline),
        pathlib.Path(args.out),
        count=args.count,
        seconds=args.seconds,
        sensor_ids=args.sensor_id,
        force=args.force,
    )


def tune(args: argparse.Namespace) -> dict:
    """Tune thresholds from labelled clips and write per-sensor overrides (beta)."""
    from bagel_mcp.tactile.tune import tune as run

    return run(
        pathlib.Path(args.pipeline),
        pathlib.Path(args.folder),
        pathlib.Path(args.labels) if args.labels else None,
        dry_run=args.dry_run,
        holdout_every=args.holdout_every,
        tolerance=args.tolerance,
        min_gain=args.min_gain,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bagel_mcp.tactile",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("topics", help="list image topics").add_argument("log")
    sub.add_parser("preview", help="dry-run the tactile reduce task").add_argument("pipeline")
    pick = sub.add_parser(
        "pick-clips",
        help="(beta) pick clips from your recording into a labelling folder",
        description="BETA. Pick short clips from the pipeline's log for labelling "
        "(camera sensors). Writes nothing outside --out; calibrations are not stored.",
    )
    pick.add_argument("pipeline", help="pipeline YAML with one reduce.tactile task")
    pick.add_argument("--out", required=True, help="labelling folder to write")
    pick.add_argument("--count", type=int, default=12, help="clips in total (default 12)")
    pick.add_argument("--seconds", type=float, default=4.0, help="clip length (default 4)")
    pick.add_argument("--sensor-id", action="append", help="only this sensor (repeatable)")
    pick.add_argument("--force", action="store_true", help="replace a non-empty --out")
    tune_parser = sub.add_parser(
        "tune",
        help="(beta) tune slip/contact thresholds from your labels",
        description="BETA. Tune contact.on_thresh, contact.off_thresh and slip.slip_thresh "
        "per sensor_id from labels.csv, score them on held-out clips, and write them as "
        "per-sensor_id overrides into the pipeline file. Never changes Bagel's defaults.",
    )
    tune_parser.add_argument("pipeline", help="the pipeline YAML the clips were picked from")
    tune_parser.add_argument("folder", help="the labelling folder (pick-clips --out)")
    tune_parser.add_argument("--labels", help="labels CSV (default: <folder>/labels.csv)")
    tune_parser.add_argument(
        "--dry-run", action="store_true", help="report what would change; write nothing"
    )
    tune_parser.add_argument(
        "--holdout-every", type=int, default=3, help="hold out every Nth clip for scoring (3)"
    )
    tune_parser.add_argument("--json", action="store_true", help="print the full JSON report")
    tune_parser.add_argument(
        "--min-gain",
        type=float,
        default=0.02,
        help="write a part only if its held-out F1 beats today's by this much (0.02)",
    )
    tune_parser.add_argument(
        "--tolerance", type=int, default=3, help="slip match tolerance in frames (3)"
    )
    return parser


def main() -> None:
    """CLI."""
    args = _parser().parse_args()
    if args.command in ("pick-clips", "tune"):
        from bagel_mcp.tactile.tune import TuneError

        try:
            result = pick_clips(args) if args.command == "pick-clips" else tune(args)
        except (TuneError, ValueError) as error:  # ValueError: config validation
            raise SystemExit(f"error: {error}") from error
        if args.command == "tune" and not args.json:
            from bagel_mcp.tactile.tune import summary

            print(summary(result))  # noqa: T201
            return
    else:
        result = topics(args.log) if args.command == "topics" else preview(args.pipeline)
    json.dump(result, sys.stdout, indent=2)
    print()  # noqa: T201


if __name__ == "__main__":
    main()
