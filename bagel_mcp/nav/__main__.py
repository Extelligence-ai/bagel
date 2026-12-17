"""Command line: ``python -m bagel_mcp.nav score <recording> [--config c.yaml]``."""

import argparse
import json
import pathlib
import sys

import pydantic
import yaml

from bagel_mcp.nav.read import RecordingError
from bagel_mcp.nav.scores import NavConfig, score


def _hint(report: dict) -> str:
    """One line naming what would turn degraded or unavailable scores into ok ones."""
    missing = sorted({m for entry in report["scores"].values() for m in entry.get("missing", [])})
    return f"record next time: {', '.join(missing) if missing else 'nothing is missing'}"


def main(argv: list[str] | None = None) -> int:
    """Run the command line; return the exit status."""
    parser = argparse.ArgumentParser(prog="python -m bagel_mcp.nav", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    scoring = commands.add_parser("score", help="print the navigation scores of a recording")
    scoring.add_argument("recording", type=pathlib.Path)
    scoring.add_argument("--config", type=pathlib.Path, help="YAML of NavConfig fields")
    args = parser.parse_args(argv)
    try:
        settings = yaml.safe_load(args.config.read_text("utf-8")) if args.config else None
        report = score(args.recording, NavConfig.model_validate(settings or {}))
    except (
        RecordingError,
        ImportError,
        OSError,
        yaml.YAMLError,
        pydantic.ValidationError,
    ) as error:
        sys.stderr.write(f"error: {error}\n")
        return 2
    sys.stderr.write(_hint(report) + "\n")
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
