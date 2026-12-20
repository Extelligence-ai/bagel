"""Prepare a host for a simulator sample's tuning study (``python -m bagel_mcp.nav setup-sample``).

Everything that needs no root, in one folder:

1. stage the driver and simulator build folders (the sample's files, the shim, the resolver,
   and the knob catalogue generated from the sample's ``knobs.yaml``);
2. build both images for this host's architecture and push them to a local registry
   (``registry:2`` on ``127.0.0.1``, started if nothing answers there), pinned by digest;
3. write ``profile.json`` (the experiment runner's local backend profile: ``runsc`` for both
   containers, the sample's limits, ``capture_installed: false``; for a sample whose
   acceptance run missed real time under gVisor, the simulator runs as operator software
   under ``runc`` instead: ``OPERATOR_SIMULATOR``), the study files
   (``space.yaml``, ``objective.yaml``, ``scenarios.dev.yaml`` and the baseline params) and
   ``sample.json`` (the pinned images);
4. make a held-out set of routes in the private holdout store, drawn on the map that came
   out of the image just built (the TurtleBot3 sample) or in the toy's open plane.

It prints the two root steps it does not take (a loop-mounted ext4 scratch, and installing
``runsc``) and the ``tune`` command line. Images are never pushed anywhere but the local
registry. It needs a source checkout: the Dockerfiles are not part of the installed package.
"""

from __future__ import annotations

import dataclasses
import json
import shlex
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import yaml

from bagel_mcp.nav import catalogue
from bagel_mcp.nav import scenarios as nav_scenarios

ROOT = Path(__file__).resolve().parents[2]
SIM = ROOT / "docker" / "nav-sim"
EXAMPLES = ROOT / "examples" / "nav_tuning"
REGISTRY = "127.0.0.1:5017"
SCRATCH = "/mnt/bagel-trial-scratch"
REGISTRY_CONTAINER = "bagel-nav-registry"
MIB, GIB = 2**20, 2**30
SCRATCH_BYTES = {"tb3": 2 * GIB, "toy": 512 * MIB}
# Fallback F1 of the sample's acceptance table: under gVisor on 4-vCPU runners the TurtleBot3
# baseline missed its goal on amd64 (0 of 10 trials, real-time factor 0.58-0.87) and on
# arm64 (real-time factor 0.49-0.57). Its simulator, an image we build, runs under runc;
# the driver stays under runsc.
OPERATOR_SIMULATOR = frozenset({"tb3"})
# Check 3 of the table: under runc the same-seed spread went past 10% in 1 of 5 amd64 runs,
# so finalists repeat 5 times.
FINALIST_REPEATS = {"tb3": 5}
HOLDOUT_COUNT = 4

SUT_FILES = {
    "toy": ("toy_sim.py", "baseline.yaml"),
    "tb3": (
        "run_sample.py",
        "run.sh",
        "make_assets.py",
        "config/nav2_params.yaml",
        "config/bridge.yaml",
        "config/recorder_qos.yaml",
        "launch/sample.launch.py",
    ),
}
# The trial limits each sample's profile allows (the runner's limits_ceiling).
LIMITS = {
    "tb3": {
        "wall_seconds": 600,
        "memory_bytes": 4 * GIB,
        "cpus": 4,
        "pids": 1024,
        "tmpfs_bytes": 512 * MIB,
        "output_files": 16,
        "output_file_bytes": 256 * MIB,
        "output_total_bytes": 256 * MIB,
    },
    "toy": {
        "wall_seconds": 300,
        "memory_bytes": 512 * MIB,
        "cpus": 1,
        "pids": 256,
        "tmpfs_bytes": 64 * MIB,
        "output_files": 16,
        "output_file_bytes": 32 * MIB,
        "output_total_bytes": 64 * MIB,
    },
}


@dataclasses.dataclass(frozen=True)
class Sample:
    """Where a sample's files are, and how its held-out routes are drawn."""

    name: str
    study: Path  # folder with space.yaml, objective.yaml and the dev scenarios
    scenarios_file: str
    baseline: Path
    map_in_image: tuple[str, ...] = ()  # files to copy out of the simulator image
    bounds: tuple[float, float, float, float] | None = None


SAMPLES = {
    "tb3": Sample(
        "tb3",
        EXAMPLES,
        "scenarios.dev.yaml",
        SIM / "tb3" / "config" / "nav2_params.yaml",
        map_in_image=(
            "/opt/ros/jazzy/share/nav2_bringup/maps/tb3_sandbox.yaml",
            "/opt/ros/jazzy/share/nav2_bringup/maps/tb3_sandbox.pgm",
        ),
    ),
    "toy": Sample(
        "toy", SIM / "toy", "scenarios.yaml", SIM / "toy" / "baseline.yaml", bounds=(-1, -1, 8, 7)
    ),
}


def stage(sample: str, output: Path, baseline: Path | None = None) -> tuple[Path, Path]:
    """Return ``(driver_context, sut_context)`` for ``sample``, written under ``output``.

    Both images carry the same catalogue (the driver checks), so build the pair from one
    staging. ``baseline`` replaces the sample's baseline params in the simulator image: a
    study starting from other params needs an image that carries them.
    """
    if sample not in SUT_FILES:
        raise ValueError(f"unknown sample {sample!r}; one of {', '.join(SUT_FILES)}")
    if not SIM.is_dir():
        raise FileNotFoundError(f"{SIM} is missing: the sample images build from a source checkout")
    knobs = catalogue.load(SIM / sample / "knobs.yaml")
    driver, sut = Path(output) / "driver", Path(output) / "sut"
    for folder in (driver, sut):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        catalogue.write(knobs, folder)
    # The schema belongs to the driver image only.
    (sut / catalogue.SCHEMA_FILE).unlink()
    shutil.copy2(SIM / "driver" / "Dockerfile", driver)
    shutil.copy2(SIM / "driver" / "driver.py", driver)
    shutil.copy2(SIM / sample / "Dockerfile", sut)
    shutil.copy2(SIM / "shim" / "shim.py", sut)
    shutil.copy2(ROOT / "bagel_mcp" / "nav" / "yamlpath.py", sut)
    for name in SUT_FILES[sample]:
        shutil.copy2(SIM / sample / name, sut)
    if baseline is not None:
        shutil.copy2(baseline, sut / SAMPLES[sample].baseline.name)
    return driver, sut


def _docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], check=True, capture_output=True, text=True)  # noqa: S603, S607
    return done.stdout


def _registry_answers(registry: str) -> bool:
    try:
        with urllib.request.urlopen(f"http://{registry}/v2/", timeout=3):
            return True
    except (urllib.error.URLError, OSError):
        return False


@dataclasses.dataclass
class Prepared:
    """What ``setup`` did, or would do on a dry run."""

    sample: str
    directory: Path
    catalogue: Path  # the driver build folder: trial-params.schema.json and nav-knobs.json
    registry: str
    scratch: str
    commands: list[list[str]]
    images: dict[str, str] | None = None
    holdout_set: str | None = None
    operator_simulator: bool = False

    def commands_text(self) -> str:
        """Return the engine commands, one per line."""
        return "".join(shlex.join(["docker", *c]) + "\n" for c in self.commands)

    def tune_command(self) -> str:
        """Return the ``tune`` command line for this folder."""
        d = self.directory
        images = self.images or {"driver": "<driver@sha256>", "sut": "<simulator@sha256>"}
        held = ["--holdout", self.holdout_set] if self.holdout_set else ["--no-holdout"]
        return shlex.join(
            [
                "python", "-m", "bagel_mcp.nav", "tune",
                "--study", str(d / "study"),
                "--space", str(d / "space.yaml"),
                "--objective", str(d / "objective.yaml"),
                "--scenarios", str(d / "scenarios.dev.yaml"),
                "--profile", str(d / "profile.json"),
                "--driver-image", images["driver"],
                "--sut-image", images["sut"],
                "--catalogue", str(self.catalogue),
                *(
                    ["--repeats", str(FINALIST_REPEATS[self.sample])]
                    if self.sample in FINALIST_REPEATS
                    else []
                ),
                *held,
            ]
        )  # fmt: skip

    def next_steps(self) -> str:
        """Return the root steps and the command that starts a study."""
        size = SCRATCH_BYTES[self.sample]
        image = "/var/lib/bagel-trial-scratch.img"
        return (
            "As root (setup-sample does not run these):\n"
            f"  truncate -s {size} {image} && mkfs.ext4 -q -F {image}\n"
            f"  mkdir -p {self.scratch} && mount -o loop {image} {self.scratch}\n"
            "  # gVisor: install runsc (https://gvisor.dev/docs/user_guide/install/), then\n"
            "  runsc install -- --platform=systrap && systemctl restart docker\n"
            + (
                "  # The simulator runs under runc (it could not keep real time under\n"
                "  # gVisor); the driver still needs runsc.\n"
                if self.operator_simulator
                else ""
            )
            + "Then, as root (the runner drives the container engine as root):\n"
            f"  {self.tune_command()}\n"
        )


def _with_study(sample: Sample, study: Path | str | None) -> Sample:
    """Return ``sample`` with its study files and baseline taken from the folder ``study``."""
    if study is None:
        return sample
    folder = Path(study).resolve()
    needed = ("space.yaml", "objective.yaml", sample.scenarios_file)
    missing = [name for name in needed if not (folder / name).is_file()]
    if missing:
        raise ValueError(f"{folder} is missing {', '.join(missing)}")
    params = yaml.safe_load((folder / "space.yaml").read_text(encoding="utf-8"))["params_file"]
    baseline = (folder / params).resolve()
    if baseline.name != sample.baseline.name:
        raise ValueError(
            f"the {sample.name} simulator reads its baseline as {sample.baseline.name}; "
            f"name {params!r} that"
        )
    return dataclasses.replace(sample, study=folder, baseline=baseline)


def _write_study_files(sample: Sample, directory: Path) -> None:
    """Copy the study files, the space pointing at a local copy of the baseline."""
    for name in ("objective.yaml",):
        shutil.copy2(sample.study / name, directory / name)
    shutil.copy2(sample.study / sample.scenarios_file, directory / "scenarios.dev.yaml")
    shutil.copy2(sample.baseline, directory / sample.baseline.name)
    space = yaml.safe_load((sample.study / "space.yaml").read_text(encoding="utf-8"))
    space["params_file"] = sample.baseline.name
    (directory / "space.yaml").write_text(yaml.safe_dump(space, sort_keys=False), "utf-8")


def _profile(
    sample: str, directory: Path, registry: str, scratch: str, operator_simulator: bool
) -> dict:
    runtimes = {"sut": "runsc", "driver": "runsc"}
    if operator_simulator:
        runtimes["operator_sut"] = "runc"
    return {
        "trials": {
            "enabled": True,
            "capture_installed": False,
            "driver_registry_prefixes": [f"{registry}/bagel-nav/sim-drivers/"],
            "software_registry_prefixes": [f"{registry}/bagel-nav/"],
            "runtimes": runtimes,
            "scratch_host_path": scratch,
            "scratch_mount": scratch,
            "scratch_max_bytes": SCRATCH_BYTES[sample],
            "capture_state_directory": str((directory / "capture").resolve()),
            "limits_ceiling": {**LIMITS[sample], "offline_grace_seconds": 300},
        }
    }


def _build(
    docker: Callable[..., str], context: Path, tag: str, commands: list[list[str]], run: bool
) -> str | None:
    """Build and push ``tag``; return its digest reference."""
    for command in (["build", "-t", tag, str(context)], ["push", tag]):
        commands.append(command)
        if run:
            docker(*command)
    if not run:
        return None
    repository = tag.rsplit(":", 1)[0]
    inspected = json.loads(docker("image", "inspect", tag))[0]
    if inspected.get("Config", {}).get("Volumes"):
        raise ValueError(f"{tag} declares a VOLUME; the runner refuses such images")
    return next(r for r in inspected["RepoDigests"] if r.startswith(repository + "@"))


def _map_from_image(
    docker: Callable[..., str], image: str, paths: tuple[str, ...], into: Path
) -> Path:
    into.mkdir(parents=True, exist_ok=True)
    container = docker("create", image).strip()
    try:
        for path in paths:
            docker("cp", f"{container}:{path}", str(into / Path(path).name))
    finally:
        docker("rm", container)
    return into / Path(paths[0]).name


def _holdout(sample: Sample, directory: Path, free_map: Path | None, count: int) -> dict:
    from bagel_mcp.nav import holdout

    dev = nav_scenarios.load(directory / "scenarios.dev.yaml")
    free = (
        holdout.FreeSpace.from_map(free_map)
        if free_map is not None
        else holdout.FreeSpace.from_bounds(*sample.bounds)
    )
    commitment = holdout.new_set(dev.world, count, dev, free)
    text = json.dumps(commitment, indent=2, sort_keys=True) + "\n"
    (directory / "holdout.commitment.json").write_text(text, encoding="utf-8")
    return commitment


def setup(  # noqa: PLR0913 -- the command line's options
    sample: str,
    directory: Path | str,
    *,
    registry: str = REGISTRY,
    scratch: str = SCRATCH,
    dry_run: bool = False,
    holdout_count: int = HOLDOUT_COUNT,
    docker: Callable[..., str] | None = None,
    registry_up: Callable[[str], bool] | None = None,
    study: Path | str | None = None,
) -> Prepared:
    """Prepare ``directory`` for a study over ``sample``; see the module docstring.

    ``study`` is a folder with the study files (the sample's own by default) whose
    ``space.yaml`` names the baseline params the study starts from; the simulator image is
    built with that baseline.
    """
    if sample not in SAMPLES:
        raise ValueError(f"unknown sample {sample!r}; one of {', '.join(SAMPLES)}")
    spec = _with_study(SAMPLES[sample], study)
    docker = docker or _docker
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    driver_context, sut_context = stage(sample, directory / "build", baseline=spec.baseline)
    _write_study_files(spec, directory)
    operator_simulator = sample in OPERATOR_SIMULATOR
    profile = _profile(sample, directory, registry, scratch, operator_simulator)
    (directory / "profile.json").write_text(json.dumps(profile, indent=2) + "\n", "utf-8")
    prepared = Prepared(sample, directory, driver_context, registry, scratch, [])
    prepared.operator_simulator = operator_simulator
    run = not dry_run
    if run and not (registry_up or _registry_answers)(registry):
        host, port = registry.rsplit(":", 1)
        start = ["run", "-d", "--name", REGISTRY_CONTAINER, "-p", f"{host}:{port}:5000"]
        prepared.commands.append([*start, "registry:2"])
        docker(*prepared.commands[-1])
    elif not run:
        prepared.commands.append(["run", "-d", "--name", REGISTRY_CONTAINER, "...", "registry:2"])
    base = f"{registry}/bagel-nav"
    driver = _build(
        docker, driver_context, f"{base}/sim-drivers/bagel-nav-driver-{sample}:local",
        prepared.commands, run,
    )  # fmt: skip
    sut = _build(
        docker, sut_context, f"{base}/bagel-nav-{sample}-sut:local", prepared.commands, run
    )
    if not run:
        return prepared
    prepared.images = {"driver": driver, "sut": sut}
    free_map = None
    if spec.map_in_image:
        free_map = _map_from_image(docker, sut, spec.map_in_image, directory / "map")
    if holdout_count:
        prepared.holdout_set = _holdout(spec, directory, free_map, holdout_count)["set"]
    record = {"sample": sample, "images": prepared.images, "holdout_set": prepared.holdout_set}
    (directory / "sample.json").write_text(json.dumps(record, indent=2) + "\n", "utf-8")
    return prepared
