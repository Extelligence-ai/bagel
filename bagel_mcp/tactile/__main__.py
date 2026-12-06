"""Tactile helpers for setting up your own sensor.

uv run python -m bagel_mcp.tactile topics <log>
List the log's image topics (candidate tactile cameras): type, frame count,
resolution, encoding and rate, read from the data.
uv run python -m bagel_mcp.tactile preview <pipeline.yaml>
Dry-run the pipeline's tactile reduce task (what preview_pipeline(tactile=...)
reports): per sensor frames kept/dropped, events, idle fraction, calibration
reused or created. Writes nothing.
"""

from __future__ import annotations

import argparse
import itertools
import json
import statistics
import sys

import yaml

from bagel_mcp.source.context import SourceContext
from bagel_mcp.tactile.logs import open_log

TASK = "bagel_mcp.pipeline.tasks.reduce.tactile"


def topics(path: str) -> list[dict]:
    """Describe every image topic from its first frames."""
    log = open_log(SourceContext.build(path, {}).factory.build())
    rows = []
    for topic, type_name in sorted(log.image_topics().items()):
        first = list(itertools.islice(log.iter_frames([topic]), 30))
        count = log.message_count(topic)
        gaps = [b.timestamp_ns - a.timestamp_ns for a, b in itertools.pairwise(first)]
        rows.append(
            {
                "topic": topic,
                "type": type_name,
                "frames": count,
                "width": first[0].width if first else None,
                "height": first[0].height if first else None,
                "encoding": first[0].encoding if first else None,
                "rate_hz": round(1e9 / statistics.median(gaps), 2) if gaps else None,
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


def main() -> None:
    """CLI."""
    parser = argparse.ArgumentParser(prog="python -m bagel_mcp.tactile", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("topics").add_argument("log")
    sub.add_parser("preview").add_argument("pipeline")
    args = parser.parse_args()
    result = topics(args.log) if args.command == "topics" else preview(args.pipeline)
    json.dump(result, sys.stdout, indent=2)
    print()  # noqa: T201


if __name__ == "__main__":
    main()
