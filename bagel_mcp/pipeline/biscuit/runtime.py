"""The scorer boundary between the `biscuit_surprise` gate and Biscuit. BETA.

The gate only talks to Biscuit through `load()` and the `Scorer` protocol. `load()`
imports ``biscuit.surprise.bagel_scorer`` from the ``biscuit-robotics[surprise]``
package (Extelligence-ai/biscuit), which runs an exported bundle with NumPy and ONNX
Runtime only: never PyTorch or MuJoCo. Biscuit is not on PyPI yet, so it is installed
from its repository, next to ``bagel-mcp[biscuit]``.

Records follow ``biscuit.surprise-1.schema.json`` next to this file, vendored from
Extelligence-ai/biscuit ``src/biscuit/surprise/biscuit.surprise-1.schema.json`` at
commit 11b37ab88656a3426075288559b906b9ff080461 (frozen 2026-12-16, with ``reason``).
"""

import importlib
import pathlib
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

SCHEMA = "biscuit.surprise/1"
INSTALL_HINT = (
    "The biscuit_surprise gate needs Biscuit's runtime: pip install 'bagel-mcp[biscuit]' "
    "plus 'biscuit-robotics[surprise] @ git+https://github.com/Extelligence-ai/biscuit' "
    "(not on PyPI yet)."
)


@dataclass(frozen=True)
class ModelSpec:
    """What a bundle expects: joint order, units, sample rate and window lengths."""

    joints: tuple[str, ...]
    units: tuple[str, ...]
    rate_hz: float
    history_steps: int
    horizon_steps: int
    feature_every_steps: int


class Scorer(Protocol):
    """Turns resampled commands and readings into `biscuit.surprise/1` records."""

    spec: ModelSpec

    def score(
        self,
        first_step: int,
        readings: np.ndarray,
        reading_age: np.ndarray,
        commands: np.ndarray,
        score_from: int,
    ) -> list[dict[str, Any]]:
        """Score every feature step at or after row `score_from`.

        Args:
            first_step: Grid index of row 0; row ``i`` is at ``(first_step + i) / rate_hz``
                seconds. Feature steps are the grid indexes divisible by
                ``feature_every_steps``.
            readings: ``[rows, joints]`` joint readings in the bundle's units, NaN before
                the first sample.
            reading_age: ``[rows, joints]`` seconds since each reading was sampled.
            commands: ``[rows, joints]`` commands in effect at each row.
            score_from: First row to score; earlier rows are context only.

        Returns:
            One record per scored step, oldest first. The scorer keeps alarm state
            (k-of-n) across calls, so calls must move forward in time.

        """


def load(bundle_dir: str | pathlib.Path) -> Scorer:
    """Load Biscuit's scorer for an exported bundle. The one place the runtime is chosen.

    Raises:
        ModuleNotFoundError: If Biscuit's runtime (or ONNX Runtime) is not installed.
        FileNotFoundError: If the bundle directory or its manifest is missing.

    """
    bundle = pathlib.Path(bundle_dir)
    if not (bundle / "bundle.json").is_file():
        raise FileNotFoundError(f"No Biscuit bundle (bundle.json) in {bundle}")
    try:
        adapter = importlib.import_module("biscuit.surprise.bagel_scorer")
    except ModuleNotFoundError as error:
        if (error.name or "").split(".")[0] not in {"biscuit", "onnxruntime"}:
            raise
        raise ModuleNotFoundError(INSTALL_HINT, name=error.name) from error
    return adapter.load(bundle)
