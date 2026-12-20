"""Held-out scenarios, kept out of the loop the way the language eval keeps its holdout.

This is the only module that opens the private store. A study gets back one comparison
of the baseline and its best candidate, rounded and with counts, never a route.

The store belongs to the same OS user as the study, so "kept out" is a convention on a
developer machine: grid and random search are code and cannot look, but before an agent
is allowed to propose candidates, move the store under another user.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import stat
from collections.abc import Callable
from pathlib import Path

import numpy as np
import yaml

from bagel_mcp.nav import scenarios as nav_scenarios
from bagel_mcp.nav.objective import Evaluation, Objective
from bagel_mcp.nav.space import Candidate
from bagel_mcp.nav.trial import (
    InfrastructureError,
    TrialRunner,
    run_checked,
    scenario_params,
)

__all__ = [
    "BUDGET",
    "CommitmentError",
    "FreeSpace",
    "Holdout",
    "InfrastructureError",
    "SpentError",
    "new_set",
    "store_root",
]

STORE_ENV = "BAGEL_NAV_HOLDOUT_DIR"
BUDGET = 3  # comparisons per set, across studies
QUANTUM = 0.05
MIN_CLEARANCE_M = 1.0  # from every dev start and goal
MIN_ROUTE_M = 2.0
_PLACEMENT_TRIES = 2000
_SET = re.compile(r"hs_[0-9a-f]{8}")


class CommitmentError(ValueError):
    """The set on disk is not the one the study committed to."""


class SpentError(RuntimeError):
    """A set's comparisons are used up."""


def store_root() -> Path:
    """Return the private store directory."""
    given = os.environ.get(STORE_ENV)
    return Path(given) if given else Path.home() / ".bagel-eval" / "nav-holdout"


def _in_git_checkout(path: Path) -> bool:
    return any((parent / ".git").exists() for parent in (path, *path.resolve().parents))


def _private(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(stat.S_IRWXU)


# -- where routes may go ----------------------------------------------------------------


class FreeSpace:
    """The places a robot may start or stop: a box, or the free cells of an occupancy map."""

    def __init__(
        self,
        cells: np.ndarray,
        resolution: float,
        origin: tuple[float, float],
        yaw: float = 0.0,
    ) -> None:
        """Hold a boolean grid of free cells; ``cells[row, col]`` with row 0 at the top."""
        self._free = np.argwhere(cells)
        self._rows, self._resolution, self._origin, self._yaw = (
            cells.shape[0],
            resolution,
            origin,
            yaw,
        )
        if not len(self._free):
            raise ValueError("The map has no free space.")

    @classmethod
    def from_bounds(cls, x0: float, y0: float, x1: float, y1: float) -> FreeSpace:
        """Every point of the box; walls are not known, so prefer a map."""
        resolution = 0.1
        cols, rows = round((x1 - x0) / resolution), round((y1 - y0) / resolution)
        return cls(np.ones((rows, cols), dtype=bool), resolution, (x0, y0))

    @classmethod
    def from_map(cls, path: Path | str, clearance: float = 0.3) -> FreeSpace:
        """Free cells of a Nav2 map (``map.yaml`` + binary PGM), kept ``clearance`` m off walls."""
        path = Path(path)
        meta = yaml.safe_load(path.read_text(encoding="utf-8"))
        data = (path.parent / meta["image"]).read_bytes()
        (magic, width, height, top), body = _pgm_header(data)
        if magic != b"P5" or top != 255:  # noqa: PLR2004 -- 8-bit binary PGM
            raise ValueError("The map image must be an 8-bit binary PGM (P5).")
        if len(body) < width * height:
            raise ValueError("The map image is shorter than its header says.")
        pixels = np.frombuffer(body[: width * height], dtype=np.uint8).reshape(height, width)
        occupied = pixels / 255.0 if meta.get("negate", 0) else (255 - pixels) / 255.0
        free = occupied < meta.get("free_thresh", 0.25)
        resolution = float(meta["resolution"])
        reach = math.ceil(clearance / resolution)
        padded = np.pad(free, reach, constant_values=False)
        kept = free.copy()
        for dy in range(-reach, reach + 1):
            for dx in range(-reach, reach + 1):
                kept &= padded[reach + dy : reach + dy + height, reach + dx : reach + dx + width]
        origin = meta["origin"]
        yaw = float(origin[2]) if len(origin) > 2 else 0.0  # noqa: PLR2004 -- [x, y, yaw]
        return cls(kept, resolution, (float(origin[0]), float(origin[1])), yaw)

    def sample(self, rng: random.Random) -> tuple[float, float, float]:
        """Return a random free pose ``(x, y, yaw)``."""
        row, col = (int(i) for i in self._free[rng.randrange(len(self._free))])
        u = (col + rng.random()) * self._resolution  # map-local, before the origin pose
        v = (self._rows - row - rng.random()) * self._resolution
        cos, sin = math.cos(self._yaw), math.sin(self._yaw)
        x = self._origin[0] + u * cos - v * sin
        y = self._origin[1] + u * sin + v * cos
        return round(x, 2), round(y, 2), round(rng.uniform(-math.pi, math.pi), 3)


def _pgm_header(data: bytes) -> tuple[tuple[bytes, int, int, int], bytes]:
    """Return (magic, width, height, maxval) and the pixels after the header; skip comments."""
    tokens: list[bytes] = []
    i = 0
    while len(tokens) < 4 and i < len(data):  # noqa: PLR2004 -- magic, width, height, maxval
        if data[i : i + 1] == b"#":
            end = data.find(b"\n", i)
            i = len(data) if end < 0 else end + 1
        elif data[i : i + 1].isspace():
            i += 1
        else:
            start = i
            while i < len(data) and not data[i : i + 1].isspace() and data[i : i + 1] != b"#":
                i += 1
            tokens.append(data[start:i])
    if len(tokens) < 4:  # noqa: PLR2004
        raise ValueError("The map image has no PGM header.")
    try:
        return (tokens[0], int(tokens[1]), int(tokens[2]), int(tokens[3])), data[i + 1 :]
    except ValueError:
        raise ValueError("The map image has a malformed PGM header.") from None


# -- the store --------------------------------------------------------------------------


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def new_set(
    world: str,
    count: int,
    dev: nav_scenarios.ScenarioSet,
    free: FreeSpace,
    *,
    rng_seed: int | None = None,
) -> dict:
    """Make a holdout set of ``count`` routes; return its commitment.

    Routes come from ``free`` with a private seed (``os.urandom``; ``rng_seed`` is for
    tests) and keep ``MIN_CLEARANCE_M`` from every dev start and goal.
    """
    root = store_root()
    if _in_git_checkout(root):
        raise ValueError(f"The holdout store {root} is in a git checkout; use a private path.")
    rng = random.Random(int.from_bytes(os.urandom(8), "big") if rng_seed is None else rng_seed)  # noqa: S311
    dev_points = [p for s in dev.scenarios for p in (s.start, *s.goals)]
    first = dev.scenarios[0]
    scenarios = []
    for number in range(1, count + 1):
        for _ in range(_PLACEMENT_TRIES):
            start, goal = free.sample(rng), free.sample(rng)
            if math.dist(start[:2], goal[:2]) < MIN_ROUTE_M or any(
                math.dist(p[:2], d[:2]) < MIN_CLEARANCE_M for p in (start, goal) for d in dev_points
            ):
                continue
            scenarios.append(
                {
                    "id": f"ho-{number:02d}",
                    "start": list(start),
                    "goals": [list(goal)],
                    "seed": rng.randrange(2**31),
                    "time_limit": max(s.time_limit for s in dev.scenarios),
                    "goal_tolerance": first.goal_tolerance,
                    **first.perturbations,
                }
            )
            break
        else:
            raise ValueError(f"Could not place route {number} in the free space.")
    body = {"schema": nav_scenarios.SCHEMA, "world": world, "scenarios": scenarios}
    nav_scenarios.parse(body)
    name = "hs_" + os.urandom(4).hex()
    _private(root)
    directory = root / name
    _private(directory)
    path = directory / "scenarios.yaml"
    path.write_text(yaml.safe_dump(body, sort_keys=False), encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return {"set": name, "scenarios_sha256": _hash(path), "scenarios": count}


def _quantize(value: float | None) -> float | None:
    return None if value is None else round(round(value / QUANTUM) * QUANTUM, 2)


class Holdout:
    """One holdout set, opened against a commitment."""

    def __init__(self, commitment: dict) -> None:
        """Open the set, refusing it unless it is exactly what was committed to."""
        name = commitment.get("set", "")
        if not _SET.fullmatch(name):
            raise CommitmentError("The commitment does not name a holdout set.")
        self.directory = store_root() / name
        path = self.directory / "scenarios.yaml"
        if not path.is_file() or _hash(path) != commitment.get("scenarios_sha256"):
            raise CommitmentError(f"Holdout set {name} is missing or is not the committed set.")
        self.commitment = {k: commitment[k] for k in ("set", "scenarios_sha256", "scenarios")}
        self.scenarios = nav_scenarios.load(path)
        if len(self.scenarios.scenarios) != commitment.get("scenarios"):
            raise CommitmentError(f"Holdout set {name} has a different number of scenarios.")
        self._log = self.directory / "evaluations.jsonl"
        self._drop_torn_line()

    def _drop_torn_line(self) -> None:
        """Drop a last line a kill left half written, so every later append starts clean."""
        if self._log.exists():
            data = self._log.read_bytes()
            if data and not data.endswith(b"\n"):
                self._log.write_bytes(data[: data.rfind(b"\n") + 1])

    def _entries(self) -> list[dict]:
        if not self._log.exists():
            return []
        return [json.loads(line) for line in self._log.read_text().splitlines() if line]

    def _append(self, entry: dict) -> None:
        with self._log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def ensure_budget(self, study: str) -> None:
        """Raise ``SpentError`` unless ``study`` may still compare (or already has)."""
        entries = self._entries()
        studies = {e["study"] for e in entries}
        if study not in studies and len(studies) >= BUDGET:
            raise SpentError(
                f"Holdout set {self.directory.name} has had its {BUDGET} comparisons; "
                "make a new one with: python -m bagel_mcp.nav holdout new"
            )

    def _claim(self, study: str) -> dict | None:
        """Spend one of the set's comparisons for ``study``; return its earlier result if any."""
        entries = self._entries()
        for entry in entries:
            if entry["study"] == study and entry["state"] == "done":
                return entry["result"]
        if study not in {e["study"] for e in entries}:
            self.ensure_budget(study)
            self._append({"study": study, "state": "started"})
        return None

    def evaluate(  # noqa: PLR0913 -- one comparison, fully specified
        self,
        study: str,
        baseline: Candidate,
        best: Candidate,
        objective: Objective,
        make_runner: Callable[[Path], TrialRunner],
        *,
        repeats: int,
        min_gain: float,
    ) -> dict:
        """Compare ``best`` with ``baseline`` on the held-out scenarios; return the aggregate only.

        ``improved`` needs the gain to exceed both ``min_gain`` of the baseline's value and
        the spread the baseline shows between repeats on these same scenarios. Both
        candidates run under a runner rooted in the store, never in the study directory.

        The two ways a baseline can be unusable are judged differently on purpose. A baseline
        that crashes or lacks a score on the held-out set (``value is None``) is kept: a crash
        on held-out scenarios is more likely flakiness than evidence about the baseline, and
        the chosen candidate must not win by default on it. A baseline that scores but breaks
        a requirement (a violation) loses to any candidate that meets them. So does one that
        has no objective value only because it missed a requirement (a goal not reached has
        no time to goal): the miss is recorded, it is not flakiness. If any one of its
        trials has no value for another reason (a crash, a missing recording), it stays
        unbeatable.
        """
        if (done := self._claim(study)) is not None:
            return done
        runner = make_runner(self.directory / "runs" / study)
        by_repeat = {
            candidate.candidate_id: [
                {
                    scenario.id: [self._judge(objective, runner, candidate, scenario, repeat)]
                    for scenario in self.scenarios.scenarios
                }
                for repeat in range(1, repeats + 1)
            ]
            for candidate in (baseline, best)
        }
        result = _compare(objective, by_repeat[baseline.candidate_id], by_repeat[best.candidate_id])
        result = {
            **{k: _quantize(v) if k.startswith("objective") else v for k, v in result.items()},
            "baseline_status": _status(objective, by_repeat[baseline.candidate_id]),
            "best_status": _status(objective, by_repeat[best.candidate_id]),
            "improved": _improved(
                objective,
                by_repeat[baseline.candidate_id],
                by_repeat[best.candidate_id],
                min_gain,
            ),
            "scenarios": len(self.scenarios.scenarios),
            "repeats": repeats,
        }
        self._append({"study": study, "state": "done", "result": result})
        return result

    def _judge(
        self,
        objective: Objective,
        runner: TrialRunner,
        candidate: Candidate,
        scenario: nav_scenarios.Scenario,
        repeat: int,
    ) -> Evaluation:
        params = scenario_params(self.scenarios, scenario, repeat, runner.declared_params)
        result = run_checked(runner, candidate, params)
        return objective.evaluate(result.scores if result.kind == "ok" else {})


def _aggregate(objective: Objective, repeats: list[dict[str, list[Evaluation]]]) -> Evaluation:
    """Combine every repeat's evaluations of one candidate."""
    merged: dict[str, list[Evaluation]] = {}
    for one in repeats:
        for scenario, evaluations in one.items():
            merged.setdefault(scenario, []).extend(evaluations)
    return objective.aggregate(merged)


def _compare(objective: Objective, baseline: list, best: list) -> dict:
    return {
        "objective_baseline": _aggregate(objective, baseline).value,
        "objective_best": _aggregate(objective, best).value,
    }


def _improved(objective: Objective, baseline: list, best: list, min_gain: float) -> bool:
    chosen, base = _aggregate(objective, best), _aggregate(objective, baseline)
    if not chosen.feasible or chosen.value is None:
        return False
    if base.value is None:
        # No value to beat: only a recorded requirement miss makes the baseline beatable.
        return _missed_a_requirement(objective, baseline)
    if not base.feasible:
        return True
    spreads = [objective.aggregate(one).value for one in baseline]
    spread = math.inf if None in spreads else max(spreads) - min(spreads)
    gain = base.value - chosen.value
    return gain > min_gain * abs(base.value) and gain > spread


def _runs(repeats: list[dict[str, list[Evaluation]]]) -> list[Evaluation]:
    return [e for one in repeats for evaluations in one.values() for e in evaluations]


def _missed_a_requirement(objective: Objective, repeats: list[dict]) -> bool:
    """Return whether every run without a value has a recorded requirement violation.

    A trial that crashed, or lacks its recording, carries only ``missing`` violations. A goal
    not reached carries a ``min`` violation as well, because the score says so.
    """
    gaps = [e for e in _runs(repeats) if e.value is None]
    return bool(gaps) and all(any(v.kind != "missing" for v in e.violations) for e in gaps)


def _status(objective: Objective, repeats: list[dict]) -> str:
    """Say in words how a candidate fared on the held-out routes (never which route)."""
    total = _aggregate(objective, repeats)
    if total.value is not None and total.feasible:
        return "met every requirement"
    if total.value is not None or _missed_a_requirement(objective, repeats):
        return "missed a requirement"
    return "could not be scored"


def commit(name: str) -> dict:
    """Return the commitment for the set called ``name`` as it stands now."""
    path = store_root() / name / "scenarios.yaml"
    if not _SET.fullmatch(name) or not path.is_file():
        raise CommitmentError(f"There is no holdout set called {name!r}.")
    count = len(yaml.safe_load(path.read_text(encoding="utf-8"))["scenarios"])
    return {"set": name, "scenarios_sha256": _hash(path), "scenarios": count}
