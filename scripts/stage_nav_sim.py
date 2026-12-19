"""Stage the build folders for a navigation simulator sample's two images.

python scripts/stage_nav_sim.py toy|tb3 OUTPUT_DIR

makes ``OUTPUT_DIR/driver`` and ``OUTPUT_DIR/sut``, each a complete Docker build context:
the sample's files, the shim and its resolver copied from the repository, and the knob
catalogue generated from the sample's ``knobs.yaml``. Both images carry the same catalogue
(the driver checks), so build the pair from one staging.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from bagel_mcp.nav import catalogue

ROOT = Path(__file__).resolve().parents[1]
SIM = ROOT / "docker" / "nav-sim"
SAMPLES = ("toy", "tb3")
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


def stage(sample: str, output: Path) -> tuple[Path, Path]:
    """Return ``(driver_context, sut_context)`` for ``sample``, written under ``output``."""
    if sample not in SAMPLES:
        raise ValueError(f"unknown sample {sample!r}; one of {', '.join(SAMPLES)}")
    knobs = catalogue.load(SIM / sample / "knobs.yaml")
    driver, sut = output / "driver", output / "sut"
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
    return driver, sut


def main(argv: list[str] | None = None) -> int:
    """Stage from the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("sample", choices=SAMPLES)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    driver, sut = stage(args.sample, args.output)
    sys.stdout.write(f"{driver}\n{sut}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
