"""Keep windows where the robot's joints disagree with what they were commanded. BETA.

A Biscuit model, trained on this robot's own recordings, forecasts what each joint
reads shortly after each command. Every feature step (e.g. 50 ms) the gate compares the
forecast with the actual readings and gets back a `biscuit.surprise/1` record whose
status is ``ok``, ``alarm``, ``ood`` (the command or state lies outside what the model
was trained on, so it makes no alarm decision) or ``abstain`` (readings are missing or
stale, or the ensemble disagrees), with a ``reason`` for every ``ood`` and ``abstain``.

The gate passes a window when any step is ``alarm``, and hands the strongest alarm
record to downstream tasks as the window's label (`write_annotations`), so slicing,
upload and `decide`/Jev naming work unchanged. Windows with ``ood`` or ``abstain``
steps are never dropped silently: their records are written under the gate's own
artifact directory for review, whether or not the window also alarmed.

The gate only observes; ``alarm`` means "look here", never "stop". Needs the
``biscuit`` extra (ONNX Runtime and NumPy; no PyTorch) and Biscuit's runtime
(``biscuit-robotics[surprise]``, installed from the Biscuit repository), which scores an
exported bundle. BETA: detection quality has not been measured on real incidents yet.
"""

import collections
import json
import logging
import math
import re
from typing import Any

import duckdb
import numpy as np

from bagel_mcp.di import module
from bagel_mcp.pipeline import base, messages
from bagel_mcp.pipeline.biscuit import runtime
from bagel_mcp.settings import settings

REVIEW = ("ood", "abstain")
# Grid tolerance in steps: log timestamps near 1.7e9 s carry ~1e-7 s of float error.
_TOLERANCE = 1e-3
_FIELD = re.compile(r"^[A-Za-z_][\w]*(\.[A-Za-z_][\w]*)*(\[\d+\])?$")


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _field_sql(topic: str, field: str) -> str:
    """DOUBLE expression for `field` of `topic`, e.g. "position[2]" or "pose.x"."""
    if not _FIELD.match(field):
        raise ValueError(
            f"Field {field!r} must be a dotted path with an optional list index, "
            "e.g. 'position[2]' or 'joint.angle'"
        )
    path, _, index = field.partition("[")
    expression = _quote_identifier(topic) + "".join(f"['{part}']" for part in path.split("."))
    if index:
        expression += f"[{int(index.rstrip(']')) + 1}]"  # DuckDB lists are 1-based
    return f"TRY_CAST({expression} AS DOUBLE)"


def _stream(config: Any, joints: int, role: str) -> tuple[str, list[str]]:  # noqa: ANN401
    """Validate a `command`/`state` entry: a topic and one field per joint."""
    match config:
        case {"topic": str(topic), "fields": list(fields)} if topic and all(
            isinstance(f, str) for f in fields
        ):
            pass
        case _:
            raise ValueError(f"'{role}' must be {{topic: <topic>, fields: [<field per joint>]}}")
    if len(fields) != joints:
        raise ValueError(f"'{role}.fields' lists {len(fields)} fields for {joints} joints")
    for field in fields:
        _field_sql(topic, field)
    return topic, fields


def _strength(record: dict[str, Any]) -> tuple[float, float]:
    """Order alarm records by score, then by the largest |z| (scores saturate near 1)."""
    z = [abs(j["z"]) for j in record["per_joint"] if j["z"] is not None]
    return (record["score"] or 0.0, max(z, default=0.0))


def _scale(unit: str, model_unit: str) -> float:
    """Factor from the declared unit to the bundle's; only degrees to radians converts."""
    if unit == model_unit:
        return 1.0
    if (unit, model_unit) == ("deg", "rad"):
        return math.pi / 180
    raise ValueError(
        f"'units' {unit!r} cannot be converted to the bundle's {model_unit!r}; declare "
        f"{model_unit!r} or 'deg' (converted to radians), or convert the data first"
    )


class BiscuitSurprise(base.ArtifactMixin, messages.TopicMessageMixin, base.Gate):
    """Pass windows where Biscuit's command-aware surprise raises an alarm. BETA."""

    def __init__(
        self,
        command: dict[str, Any],
        state: dict[str, Any],
        joints: list[str],
        units: str | list[str],
        bundle_dir: str,
    ) -> None:
        """Initialize the gate.

        Args:
            command (dict): ``{topic, fields}``: the topic carrying joint commands and the
                field holding each joint's command, in `joints` order, e.g.
                ``{topic: /arm/command, fields: [position[0], position[1]]}``.
            state (dict): ``{topic, fields}``: the same for joint readings.
            joints (list[str]): Joint names, in the order the model was trained on.
            units (str | list[str]): Units of commands and readings, one for all joints
                or one per joint. Declared, never guessed: each must be the bundle's unit
                (radians) or ``deg``, which the gate converts to radians.
            bundle_dir (str): The exported Biscuit bundle (``bundle.json`` plus the files
                it pins). Loading refuses any file that differs from ``bundle.json``.

        Raises:
            ValueError: If the config does not match the bundle's joints or units, or a
                bundle file differs from its manifest.
            FileNotFoundError: If the bundle is missing.
            ModuleNotFoundError: If Biscuit's runtime is not installed.

        """
        logging.warning("The biscuit_surprise gate is BETA.")
        if not joints or not all(isinstance(j, str) for j in joints):
            raise ValueError("'joints' must be a non-empty list of joint names")
        self._command = _stream(command, len(joints), "command")
        self._state = _stream(state, len(joints), "state")
        unit_list = [units] * len(joints) if isinstance(units, str) else list(units)
        if len(unit_list) != len(joints):
            raise ValueError(f"'units' lists {len(unit_list)} units for {len(joints)} joints")
        self._scorer = runtime.load(bundle_dir)
        spec = self._scorer.spec
        if tuple(joints) != tuple(spec.joints):
            raise ValueError(f"'joints' {joints} differ from the bundle's {list(spec.joints)}")
        self._scale = np.array([_scale(u, m) for u, m in zip(unit_list, spec.units, strict=True)])
        self._step_seconds = 1.0 / spec.rate_hz
        self._last_scored: int | None = None
        self._data_start: int | None = None
        self._annotations: dict[str, Any] = {}

    def _series(
        self,
        relation: duckdb.DuckDBPyRelation,
        topic: str,
        fields: list[str],
    ) -> tuple[np.ndarray, np.ndarray]:
        """Timestamps and ``[samples, joints]`` values of one topic, oldest first."""
        ts = settings.TIMESTAMP_SECONDS_COLUMN_NAME
        columns = ", ".join(_field_sql(topic, field) for field in fields)
        rows = (
            relation.filter(f"{_quote_identifier(topic)} IS NOT NULL")
            .project(f"{_quote_identifier(ts)}, {columns}")
            .order(_quote_identifier(ts))
            .fetchall()
        )
        if not rows:
            return np.empty(0), np.empty((0, len(fields)))
        data = np.asarray(rows, dtype=np.float64)
        return data[:, 0], data[:, 1:] * self._scale  # in the bundle's units

    def _resample(
        self, times: np.ndarray, values: np.ndarray, grid: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Hold the last sample at or before each grid time; NaN and inf age before any."""
        joints = values.shape[1]
        index = np.searchsorted(times, grid + _TOLERANCE * self._step_seconds, side="right") - 1
        held = np.full((grid.size, joints), np.nan)
        age = np.full((grid.size, joints), np.inf)
        valid = index >= 0
        held[valid] = values[index[valid]]
        age[valid] = (grid[valid] - times[index[valid]])[:, None]
        return held, age

    def evaluate(self, asof_seconds: float, lookback: base.Lookback | None) -> bool:
        """Implement `base.Gate.evaluate`."""
        if lookback is None or lookback.unit == base.Unit.FRAME or lookback.last <= 0:
            raise ValueError(
                "The biscuit_surprise gate needs a positive time-based lookback, e.g. "
                "{last: 10, unit: second}: it scores the readings of that window."
            )
        self._annotations = {}
        spec = self._scorer.spec
        context_steps = spec.history_steps + spec.horizon_steps
        context = context_steps * self._step_seconds
        query = base.Lookback(
            last=math.ceil(lookback.to_seconds() + context) + 1, unit=base.Unit.SECOND
        )
        relation = self.to_duckdb(
            topics=[self._command[0], self._state[0]], asof_seconds=asof_seconds, lookback=query
        )
        command_times, command_values = self._series(relation, *self._command)
        state_times, state_values = self._series(relation, *self._state)

        if self._data_start is None:
            if not (command_times.size and state_times.size):
                return False  # nothing recorded yet: no step can be scored, none abstains
            # Steps before both topics have published plus a full model context are never
            # scored; after that, missing or stale readings come back as `abstain`.
            began = max(command_times[0], state_times[0]) * spec.rate_hz
            self._data_start = math.ceil(began - _TOLERANCE) + context_steps - 1
        last = math.floor(asof_seconds * spec.rate_hz + _TOLERANCE)
        score_first = max(
            math.ceil((asof_seconds - lookback.to_seconds()) * spec.rate_hz - _TOLERANCE),
            self._data_start,
            -math.inf if self._last_scored is None else self._last_scored + 1,
        )
        if score_first > last:
            return False
        first = score_first - context_steps
        grid = np.arange(first, last + 1) / spec.rate_hz
        readings, age = self._resample(state_times, state_values, grid)
        commands, _ = self._resample(command_times, command_values, grid)
        records = self._scorer.score(first, readings, age, commands, score_from=context_steps)
        self._last_scored = last

        if review := [r for r in records if r["status"] in REVIEW]:
            self._write_review(asof_seconds, records, review)
        alarms = [r for r in records if r["status"] == "alarm"]
        if not alarms:
            return False
        self._annotations = max(alarms, key=_strength)
        logging.info(
            "biscuit_surprise gate %s: alarm at t=%s on %s (score %s)",
            self.name,
            self._annotations["t"],
            self._annotations["likely_joint"],
            self._annotations["score"],
        )
        return True

    def _write_review(self, asof_seconds: float, records: list[dict], review: list[dict]) -> None:
        """Keep a window's ood/abstain records for review instead of dropping them."""
        counts = {status: 0 for status in ("ok", "alarm", *REVIEW)}
        for record in records:
            counts[record["status"]] += 1
        reasons = dict(sorted(collections.Counter(r["reason"] for r in review).items()))
        path = self.artifact_path(asof_seconds, ".json")
        path.write_text(
            json.dumps(
                {
                    "asof_seconds": asof_seconds,
                    "counts": counts,
                    "reasons": reasons,
                    "records": review,
                    "beta": True,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        logging.warning(
            "biscuit_surprise gate %s: %d ood and %d abstain steps (%s) in the window ending "
            "%s; records kept for review at %s",
            self.name,
            counts["ood"],
            counts["abstain"],
            ", ".join(f"{reason}: {n}" for reason, n in reasons.items()),
            asof_seconds,
            path,
        )

    def annotations(self) -> dict[str, Any]:
        """Implement `base.Gate.annotations`: the `biscuit.surprise/1` alarm record."""
        return dict(self._annotations)


def register() -> None:
    """Register module for dependency injection."""
    module.global_registry[__name__] = BiscuitSurprise
