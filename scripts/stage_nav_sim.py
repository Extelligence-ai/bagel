"""Stage the build folders for a navigation simulator sample's two images.

python scripts/stage_nav_sim.py toy|tb3 OUTPUT_DIR

makes ``OUTPUT_DIR/driver`` and ``OUTPUT_DIR/sut``, each a complete Docker build context:
the sample's files, the shim and its resolver copied from the repository, and the knob
catalogue generated from the sample's ``knobs.yaml``. Both images carry the same catalogue
(the driver checks), so build the pair from one staging. ``python -m bagel_mcp.nav
setup-sample`` stages, builds and pushes in one step.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from bagel_mcp.nav.setup_sample import SUT_FILES, stage

SAMPLES = tuple(SUT_FILES)
__all__ = ["SAMPLES", "stage"]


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
