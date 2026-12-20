"""Navigation scoring and tuning from the command line.

python -m bagel_mcp.nav score <recording> [--config c.yaml]
python -m bagel_mcp.nav tune --study DIR --space space.yaml ...
python -m bagel_mcp.nav show DIR
python -m bagel_mcp.nav holdout new --world W --count N --dev scenarios.dev.yaml ...
python -m bagel_mcp.nav setup-sample [--tb3|--toy] --dir DIR [--dry-run]
"""

import argparse
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable

import pydantic
import yaml

from bagel_mcp.nav.read import RecordingError
from bagel_mcp.nav.scores import NavConfig, score

EXIT_USAGE, EXIT_STOPPED, EXIT_REFUSED, EXIT_INTERRUPTED = 2, 3, 4, 130
STRATEGIES = ("auto", "grid", "random")


def _hint(report: dict) -> str:
    """One line naming what would turn degraded or unavailable scores into ok ones."""
    missing = sorted({m for entry in report["scores"].values() for m in entry.get("missing", [])})
    return f"record next time: {', '.join(missing) if missing else 'nothing is missing'}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m bagel_mcp.nav", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    scoring = commands.add_parser("score", help="print the navigation scores of a recording")
    scoring.add_argument("recording", type=pathlib.Path)
    scoring.add_argument("--config", type=pathlib.Path, help="YAML of NavConfig fields")

    tune = commands.add_parser(
        "tune",
        help="tune a params file against simulated scenarios (resumes a study left half done)",
        description="Search the knobs in a space file; score every trial; keep a result only"
        " if it also wins on held-out scenarios. Nothing outside the study folder is written.",
    )
    inputs = tune.add_argument_group("what to tune")
    inputs.add_argument(
        "--study", type=pathlib.Path, required=True, help="study folder (made, or resumed)"
    )
    inputs.add_argument(
        "--space", type=pathlib.Path, required=True, help="space.yaml: the knobs and ranges"
    )
    inputs.add_argument("--objective", type=pathlib.Path, required=True, help="objective.yaml")
    inputs.add_argument("--scenarios", type=pathlib.Path, required=True, help="dev scenarios YAML")
    runs = tune.add_argument_group("where trials run")
    runs.add_argument(
        "--profile", type=pathlib.Path, required=True, help="JSON with the trial profile"
    )
    runs.add_argument("--driver-image", required=True, help="driver image pinned by @sha256")
    runs.add_argument("--sut-image", required=True, help="simulator image pinned by @sha256")
    runs.add_argument(
        "--nav-config", type=pathlib.Path, help="YAML of NavConfig fields for scoring"
    )
    runs.add_argument(
        "--catalogue",
        type=pathlib.Path,
        help="folder with the driver's trial-params.schema.json and nav-knobs.json; the space"
        " must fit it. Needed for scenarios with perturbations: they are declared there",
    )
    runs.add_argument(
        "--trial-wall-seconds", type=int, default=600, help="wall limit per trial (600)"
    )
    search = tune.add_argument_group("how to search")
    search.add_argument(
        "--strategy", choices=STRATEGIES, default="auto", help="grid if it fits (auto)"
    )
    search.add_argument("--seed", type=int, default=0, help="seed for random search (0)")
    search.add_argument("--max-candidates", type=int, default=24, help="candidates to explore (24)")
    search.add_argument(
        "--max-wall-minutes",
        type=float,
        default=480,
        help="exploring time, counted across resumes (480)",
    )
    search.add_argument(
        "--finalists", type=int, default=3, help="candidates re-run with repeats (3)"
    )
    search.add_argument("--repeats", type=int, default=3, help="repeats per finalist scenario (3)")
    search.add_argument("--min-gain", type=float, default=0.05, help="held-out gain needed (0.05)")
    search.add_argument("--patience", type=int, help="stop after this many candidates without gain")
    search.add_argument("--keep-recordings", choices=("finalists", "all"), default="finalists",
                        help="recordings kept after scoring (finalists)")  # fmt: skip
    held = tune.add_mutually_exclusive_group(required=True)
    held.add_argument(
        "--holdout", metavar="SET", help="held-out set to validate on (see holdout new)"
    )
    held.add_argument(
        "--no-holdout", action="store_true", help="skip validation: nothing is accepted"
    )

    show = commands.add_parser("show", help="print a study's candidates from its ledger")
    show.add_argument("study", type=pathlib.Path)

    holdout = commands.add_parser("holdout", help="manage the private held-out scenarios")
    kinds = holdout.add_subparsers(dest="action", required=True)
    new = kinds.add_parser("new", help="make a held-out set and print its commitment")
    new.add_argument("--world", required=True, help="world name, as in the dev scenarios")
    new.add_argument("--count", type=int, default=4, help="routes in the set (4)")
    new.add_argument(
        "--dev", type=pathlib.Path, required=True, help="dev scenarios to keep clear of"
    )
    where = new.add_mutually_exclusive_group(required=True)
    where.add_argument("--bounds", help="X0,Y0,X1,Y1 box to sample (write --bounds=-5,-5,5,5)")
    where.add_argument("--map", type=pathlib.Path, help="Nav2 map.yaml: sample its free cells")
    new.add_argument("--clearance", type=float, default=0.3, help="metres kept off walls (0.3)")

    _add_setup_sample(commands)
    return parser


def _add_setup_sample(commands: argparse._SubParsersAction) -> None:
    sample = commands.add_parser(
        "setup-sample",
        help="build a simulator sample's images locally and write a ready study folder",
        description="Stage, build and push the sample's driver and simulator images to a local"
        " registry (never a public one), write the runner profile and the study files, and make"
        " a held-out set. Prints the root steps it does not take. Needs a source checkout.",
    )
    which = sample.add_mutually_exclusive_group()
    which.add_argument("--tb3", dest="sample", action="store_const", const="tb3",
                       help="TurtleBot3 + Nav2 + Gazebo (the default)")  # fmt: skip
    which.add_argument("--toy", dest="sample", action="store_const", const="toy",
                       help="the toy simulator: seconds a trial, to try the loop")  # fmt: skip
    sample.set_defaults(sample="tb3")
    sample.add_argument("--dir", type=pathlib.Path, required=True, help="folder to write")
    sample.add_argument(
        "--registry", default="127.0.0.1:5017", help="local registry (127.0.0.1:5017)"
    )
    sample.add_argument("--scratch", default="/mnt/bagel-trial-scratch",
                        help="loop-mounted ext4 scratch for trial outputs")  # fmt: skip
    sample.add_argument("--holdout-count", type=int, default=4, help="held-out routes (4; 0: none)")
    sample.add_argument("--study", type=pathlib.Path, metavar="FOLDER",
                        help="study files to use instead of the sample's: space.yaml,"
                        " objective.yaml, the scenarios file and the baseline params its"
                        " space names; the simulator image carries that baseline")  # fmt: skip
    sample.add_argument("--dry-run", action="store_true", help="write files, build nothing")


def _nav_config(args: argparse.Namespace) -> NavConfig:
    settings = yaml.safe_load(args.nav_config.read_text("utf-8")) if args.nav_config else None
    return NavConfig.model_validate(settings or {})


def _default_factory(args: argparse.Namespace, space: object, declared: object) -> Callable:
    from bagel_mcp.nav import runner

    return runner.make_factory(
        args.profile,
        space,
        driver_image=args.driver_image,
        software_image=args.sut_image,
        config=_nav_config(args),
        wall_seconds=args.trial_wall_seconds,
        declared_params=declared,
    )


def _tune(args: argparse.Namespace, make_factory: Callable) -> int:
    from bagel_mcp.nav import holdout, study
    from bagel_mcp.nav import objective as nav_objective
    from bagel_mcp.nav import scenarios as nav_scenarios
    from bagel_mcp.nav import space as nav_space

    space = nav_space.load(args.space)
    objective = nav_objective.load(args.objective)
    scenarios = nav_scenarios.load(args.scenarios)
    catalogue, declared = None, ()
    if args.catalogue:
        from bagel_mcp.nav import runner

        catalogue = runner.load_catalogue(args.catalogue)
        taken = {*space.knobs, *nav_space.SCENARIO_PARAMS}
        declared = sorted(set(catalogue[0]["properties"]) - taken)
    chosen = holdout.Holdout(holdout.commit(args.holdout)) if args.holdout else None
    options = study.Options(
        max_candidates=args.max_candidates,
        max_wall_minutes=args.max_wall_minutes,
        finalists=args.finalists,
        repeats=args.repeats,
        min_gain=args.min_gain,
        patience=args.patience,
        strategy=args.strategy,
        seed=args.seed,
        keep_recordings=args.keep_recordings,
    )
    running = study.Study(
        args.study, space, objective, scenarios, make_factory(args, space, declared),
        params_file=args.space.parent / space.params_file, options=options, holdout=chosen,
        catalogue=catalogue,
    )  # fmt: skip
    try:
        outcome = running.run()
    except study.StudyStopped as stopped:
        sys.stderr.write(
            f"stopped ({stopped.reason}): {stopped.detail}\nrun the same command to resume\n"
        )
        return EXIT_STOPPED
    except study.BaselineUnscoredError as refused:
        sys.stderr.write(f"refused: {refused}\n")
        return EXIT_REFUSED
    sys.stdout.write(f"{outcome.decision}\nstudy: {args.study}\n")
    for note in outcome.notes:
        sys.stdout.write(f"note: {note}\n")
    return 0


def _holdout_new(args: argparse.Namespace) -> int:
    from bagel_mcp.nav import holdout
    from bagel_mcp.nav import scenarios as nav_scenarios

    if args.bounds:
        box = [float(v) for v in args.bounds.split(",")]
        if len(box) != 4:  # noqa: PLR2004 -- x0, y0, x1, y1
            raise ValueError("--bounds is X0,Y0,X1,Y1.")
        free = holdout.FreeSpace.from_bounds(*box)
    else:
        free = holdout.FreeSpace.from_map(args.map, args.clearance)
    commitment = holdout.new_set(args.world, args.count, nav_scenarios.load(args.dev), free)
    sys.stdout.write(json.dumps(commitment, indent=2) + "\n")
    sys.stderr.write(f"use it with: tune --holdout {commitment['set']}\n")
    return 0


def _score(args: argparse.Namespace) -> int:
    settings = yaml.safe_load(args.config.read_text("utf-8")) if args.config else None
    report = score(args.recording, NavConfig.model_validate(settings or {}))
    sys.stderr.write(_hint(report) + "\n")
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


def _show(args: argparse.Namespace) -> int:
    from bagel_mcp.nav import study

    sys.stdout.write(study.show(args.study))
    return 0


def _setup_sample(args: argparse.Namespace) -> int:
    from bagel_mcp.nav import setup_sample

    prepared = setup_sample.setup(
        args.sample,
        args.dir,
        registry=args.registry,
        scratch=args.scratch,
        dry_run=args.dry_run,
        holdout_count=args.holdout_count,
        study=args.study,
    )
    if args.dry_run:
        sys.stdout.write("dry run: nothing built. It would run:\n" + prepared.commands_text())
    else:
        sys.stdout.write(f"images: {json.dumps(prepared.images)}\n")
    sys.stdout.write(f"wrote {prepared.directory}\n" + prepared.next_steps())
    return 0


def main(argv: list[str] | None = None, *, make_factory: Callable | None = None) -> int:
    """Run the command line; return the exit status."""
    args = _parser().parse_args(argv)
    try:
        if args.command == "score":
            return _score(args)
        if args.command == "tune":
            return _tune(args, make_factory or _default_factory)
        return {"show": _show, "setup-sample": _setup_sample, "holdout": _holdout_new}[
            args.command
        ](args)
    except KeyboardInterrupt:
        sys.stderr.write("interrupted; run the same command to resume\n")
        return EXIT_INTERRUPTED
    except (
        RecordingError,
        ImportError,
        OSError,
        ValueError,
        RuntimeError,
        subprocess.CalledProcessError,
        yaml.YAMLError,
        pydantic.ValidationError,
    ) as error:
        sys.stderr.write(f"error: {error}\n")
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
