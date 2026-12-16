"""Score command/response windows with an exported Biscuit model. BETA, PROVISIONAL.

The `biscuit_surprise` gate only talks to this module through `load()` and the `Scorer`
protocol. The implementation below is a stand-in for Biscuit's own NumPy runtime
(Biscuit spec 4.5), written against the `biscuit.surprise/1` record (spec 4.4) so the
gate can be built and tested before that runtime ships. When it does, `load()` returns
Biscuit's scorer instead and the rest of this file goes.

The stand-in reads two files:

- an ONNX forecaster with inputs ``readings``, ``commands`` (both ``[batch, H, joints]``)
  and ``future_commands`` (``[batch, K, joints]``), optionally ``reading_age``
  (``[batch, H, joints]``, seconds); outputs ``mean`` and ``std`` of the next K readings
  (``[batch, members, K, joints]``, or ``[batch, K, joints]`` for a single model) and,
  optionally, a pooled ``embedding`` (``[batch, D]``);
- alarm settings (JSON, ``biscuit.alarm_settings/0``, a Bagel-side stand-in for
  Biscuit's calibration file): joints, units, rate, H and K, the conformal band
  half-width per joint, the alarm threshold and k-of-n rule, the out-of-distribution
  and abstain thresholds, and provenance hashes.

Records follow ``biscuit.surprise-1.schema.json`` next to this file, vendored from
Extelligence-ai/biscuit ``src/biscuit/surprise/biscuit.surprise-1.schema.json`` at
commit 11b37ab88656a3426075288559b906b9ff080461 (frozen 2026-12-16, with ``reason``).
Two stand-ins differ from what Biscuit will emit: ``score`` is the two-sided normal
probability of the largest per-joint |z|, not the classifier head's P(fault), and
``model_sha256`` hashes the ONNX file, not a model bundle manifest. A step with a
missing or stale reading in its window is ``abstain`` (reason ``stale_input``) with a
null score, so a silent sensor never raises an alarm.

Only ONNX Runtime and NumPy are imported: never PyTorch or MuJoCo.
"""

import collections
import hashlib
import json
import math
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
import onnxruntime

SCHEMA = "biscuit.surprise/1"
SETTINGS_SCHEMA = "biscuit.alarm_settings/0"
REQUIRED_INPUTS = ("readings", "commands", "future_commands")
# A reading compared with the forecast must be at most this many steps old (sample jitter).
_FRESH_STEPS = 1.5
_WHOLE_STEP_TOLERANCE = 1e-6
_SINGLE_MODEL_RANK = 3
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ModelSpec:
    """What a model expects: joint order, units, sample rate and window lengths."""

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
            readings: ``[rows, joints]`` joint readings, NaN before the first sample.
            reading_age: ``[rows, joints]`` seconds since each reading was sampled.
            commands: ``[rows, joints]`` commands in effect at each row.
            score_from: First row to score; earlier rows are context only.

        Returns:
            One record per scored step, oldest first. The scorer keeps alarm state
            (k-of-n) across calls, so calls must move forward in time.

        """


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _positive(settings: dict, key: str) -> float:
    value = settings.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
        raise ValueError(f"Alarm settings {key!r} must be a positive number, got {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"Alarm settings {key!r} must be finite")
    return float(value)


def _per_joint(settings: dict, key: str, joints: int, positive: bool = False) -> np.ndarray:
    values = np.asarray(settings.get(key, []), dtype=np.float64)
    if values.shape != (joints,) or not np.all(np.isfinite(values)):
        raise ValueError(f"Alarm settings {key!r} must hold one finite number per joint")
    if positive and not np.all(values > 0):
        raise ValueError(f"Alarm settings {key!r} must be positive")
    return values


def _spec(settings: dict) -> ModelSpec:
    if settings.get("schema") != SETTINGS_SCHEMA:
        raise ValueError(
            f"Alarm settings schema is {settings.get('schema')!r}; this Bagel reads "
            f"{SETTINGS_SCHEMA!r}"
        )
    joints = settings.get("joints")
    units = settings.get("units")
    if not joints or not all(isinstance(j, str) for j in joints):
        raise ValueError("Alarm settings 'joints' must be a non-empty list of names")
    if not isinstance(units, list) or len(units) != len(joints):
        raise ValueError("Alarm settings 'units' must name one unit per joint")
    rate_hz = _positive(settings, "rate_hz")
    history, horizon = settings.get("history_steps"), settings.get("horizon_steps")
    for key, value in (("history_steps", history), ("horizon_steps", horizon)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"Alarm settings {key!r} must be a whole number of at least 1")
    every = _positive(settings, "feature_step_seconds") * rate_hz
    if abs(every - round(every)) > _WHOLE_STEP_TOLERANCE:
        raise ValueError("Alarm settings 'feature_step_seconds' must be a whole number of steps")
    return ModelSpec(
        joints=tuple(joints),
        units=tuple(units),
        rate_hz=rate_hz,
        history_steps=history,
        horizon_steps=horizon,
        feature_every_steps=round(every),
    )


class OnnxScorer:
    """Provisional scorer: ONNX forecaster plus NumPy surprise, OOD, abstain and alarm."""

    def __init__(self, model_path: pathlib.Path, settings_path: pathlib.Path) -> None:
        """Load the model and its alarm settings; refuse a model they were not made for."""
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        self.spec = _spec(settings)
        joints = len(self.spec.joints)
        model_sha256 = _sha256(model_path)
        provenance = settings.get("provenance") or {}
        declared = provenance.get("model_sha256")
        if declared and declared != model_sha256:
            raise ValueError(
                f"{model_path} is not the model these alarm settings were calibrated for "
                f"(sha256 {model_sha256[:12]}..., settings expect {str(declared)[:12]}...)"
            )
        manifest = provenance.get("dataset_manifest_sha256")
        if not isinstance(manifest, str) or not _SHA256.match(manifest):
            raise ValueError("Alarm settings 'provenance.dataset_manifest_sha256' must be a sha256")
        commit = provenance.get("code_commit")
        if commit is not None and not isinstance(commit, str):
            raise ValueError("Alarm settings 'provenance.code_commit' must be a string or null")
        self._half_width = _per_joint(settings, "band_half_width", joints, positive=True)
        alarm = settings.get("alarm") or {}
        self._threshold = _positive(alarm, "score_threshold")
        if self._threshold >= 1:
            raise ValueError("Alarm settings 'alarm.score_threshold' is a probability below 1")
        self._k, self._n = alarm.get("k", 1), alarm.get("n", 1)
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (self._k, self._n)):
            raise ValueError("Alarm settings 'alarm.k' and 'alarm.n' must be whole numbers")
        if not 1 <= self._k <= self._n:
            raise ValueError("Alarm settings need 1 <= alarm.k <= alarm.n")
        ood = settings.get("ood") or {}
        self._ood_threshold = _positive(ood, "threshold")
        self._command_mean = _per_joint(ood, "command_mean", joints)
        self._command_std = _per_joint(ood, "command_std", joints, positive=True)
        self._command_median = _positive(ood, "command_novelty_median")
        self._embedding = None
        if ood.get("embedding_mean") is not None and ood.get("embedding_precision") is not None:
            self._embedding = (
                np.asarray(ood["embedding_mean"], np.float64),
                np.asarray(ood["embedding_precision"], np.float64),
                _positive(ood, "embedding_median"),
            )
        abstain = settings.get("abstain") or {}
        self._disagreement = _positive(abstain, "disagreement_threshold")
        self._max_age = _positive(abstain, "max_reading_age_seconds")
        self._provenance = {
            "model_sha256": model_sha256,
            "calibration_sha256": _sha256(settings_path),
            "dataset_manifest_sha256": manifest,
            "code_commit": commit,
        }

        self._session = onnxruntime.InferenceSession(
            str(model_path), providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._session.get_inputs()}
        self._outputs = [o.name for o in self._session.get_outputs()]
        missing = [name for name in REQUIRED_INPUTS if name not in self._inputs]
        missing += [name for name in ("mean", "std") if name not in self._outputs]
        if missing:
            raise ValueError(f"{model_path} lacks the inputs/outputs {missing}")
        self._recent: collections.deque[bool] = collections.deque(maxlen=self._n)
        self._last_step: int | None = None

    def _forecast(
        self, readings: np.ndarray, reading_age: np.ndarray, commands: np.ndarray, rows: np.ndarray
    ) -> dict[str, np.ndarray]:
        """Run the model for forecast origins K steps before each scored row."""
        history, horizon = self.spec.history_steps, self.spec.horizon_steps
        origin = rows - horizon
        past = origin[:, None] + np.arange(-history + 1, 1)
        future = origin[:, None] + np.arange(1, horizon + 1)
        history_ok = np.isfinite(readings[past]).all(axis=1) & (
            reading_age[past] <= self._max_age
        ).all(axis=1)  # [batch, joints]
        feeds = {
            "readings": np.nan_to_num(readings[past]).astype(np.float32),
            "commands": np.nan_to_num(commands[past]).astype(np.float32),
            "future_commands": np.nan_to_num(commands[future]).astype(np.float32),
        }
        if "reading_age" in self._inputs:
            feeds["reading_age"] = np.minimum(reading_age[past], 1e6).astype(np.float32)
        out = dict(zip(self._outputs, self._session.run(None, feeds), strict=True))
        mean, std = out["mean"].astype(np.float64), out["std"].astype(np.float64)
        if mean.ndim == _SINGLE_MODEL_RANK:  # [batch, K, joints]: one ensemble member
            mean, std = mean[:, None], std[:, None]
        # History may hold a reading up to `max_reading_age_seconds` old, but a reading
        # compared with the forecast must be a new sample: a held value would look like
        # a frozen joint and raise a false alarm.
        fresh_limit = min(self._max_age, _FRESH_STEPS / self.spec.rate_hz)
        actual = readings[future]
        return {
            "mean": mean,
            "std": std,
            "embedding": out.get("embedding"),
            "actual": actual,
            # A joint is usable at a step when its whole window holds valid readings.
            "usable": history_ok
            & (np.isfinite(actual) & (reading_age[future] <= fresh_limit)).all(axis=1),
            "future_commands": commands[future],
        }

    def _embedding_distance(self, embedding: np.ndarray | None) -> np.ndarray | None:
        if embedding is None or self._embedding is None:
            return None
        mean, precision, median = self._embedding
        delta = embedding.astype(np.float64) - mean
        distance = np.sqrt(np.maximum(np.einsum("bi,ij,bj->b", delta, precision, delta), 0.0))
        return distance / median

    def score(
        self,
        first_step: int,
        readings: np.ndarray,
        reading_age: np.ndarray,
        commands: np.ndarray,
        score_from: int,
    ) -> list[dict[str, Any]]:
        """Implement `Scorer.score`."""
        spec = self.spec
        start = max(score_from, spec.history_steps + spec.horizon_steps - 1)
        rows = np.array(
            [
                row
                for row in range(start, readings.shape[0])
                if (first_step + row) % spec.feature_every_steps == 0
            ],
            dtype=np.int64,
        )
        if rows.size == 0:
            return []
        f = self._forecast(readings, reading_age, commands, rows)
        members = f["mean"].shape[1]
        center = f["mean"].mean(axis=1)
        spread = f["mean"].std(axis=1)
        sigma = np.sqrt((f["std"] ** 2).mean(axis=1) + spread**2)
        residual = f["actual"] - center
        usable = f["usable"]  # [batch, joints]
        with np.errstate(invalid="ignore", divide="ignore"):
            # Mean signed values over the readings each step scored; null (NaN here) for
            # joints with a missing or stale reading in the window.
            z = np.where(usable, (residual / sigma).mean(axis=1), np.nan)
            band_ratio = np.where(usable, residual.mean(axis=1) / self._half_width, np.nan)
            disagreement = np.nan_to_num(
                (spread / f["std"].mean(axis=1)).max(axis=(1, 2)), nan=np.inf
            )
        raw_novelty = np.abs((f["future_commands"] - self._command_mean) / self._command_std)
        novelty = np.nan_to_num(raw_novelty, nan=np.inf).max(axis=(1, 2)) / self._command_median
        embedding = self._embedding_distance(f["embedding"])

        records = []
        for i, row in enumerate(rows):
            step = first_step + int(row)
            if self._last_step is not None and step - self._last_step != spec.feature_every_steps:
                self._recent.clear()  # a gap: k-of-n only counts consecutive steps
            self._last_step = step
            distance = None if embedding is None else float(embedding[i])
            stale = not usable[i].all()
            # Stand-in for the classifier head's P(fault): the two-sided normal
            # probability of the largest |z|. Null exactly when the input is stale.
            score = None if stale else math.erf(float(np.abs(z[i]).max()) / math.sqrt(2))
            ood_command = bool(novelty[i] > self._ood_threshold)
            ood_embedding = distance is not None and distance > self._ood_threshold
            # Precedence (schema): stale input > ood > disagreement > alarm > ok.
            if stale:
                status, reason = "abstain", "stale_input"
            elif ood_command or ood_embedding:
                status = "ood"
                reason = (
                    "ood_both"
                    if ood_command and ood_embedding
                    else "ood_command"
                    if ood_command
                    else "ood_embedding"
                )
            elif members > 1 and disagreement[i] > self._disagreement:
                status, reason = "abstain", "disagreement"
            else:
                status, reason = "ok", None
            candidate = status == "ok" and score is not None and score >= self._threshold
            self._recent.append(candidate)
            if candidate and sum(self._recent) >= self._k:
                status = "alarm"
            records.append(
                self._record(
                    step,
                    (status, reason),
                    score,
                    z[i],
                    band_ratio[i],
                    {"embedding": distance, "command_novelty": float(novelty[i])},
                    None if members == 1 else float(disagreement[i]),
                    members,
                )
            )
        return records

    def _record(  # noqa: PLR0913
        self,
        step: int,
        status: tuple[str, str | None],
        score: float | None,
        z: np.ndarray,
        band_ratio: np.ndarray,
        ood: dict[str, float | None],
        disagreement: float | None,
        members: int,
    ) -> dict[str, Any]:
        def number(value: float | None, digits: int = 4) -> float | None:
            if value is None or not math.isfinite(value):
                return None
            return round(float(value), digits)

        magnitude = np.where(np.isfinite(z), np.abs(z), -1.0)
        return {
            "schema": SCHEMA,
            "t": round(step / self.spec.rate_hz, 6),
            "status": status[0],
            "reason": status[1],
            "score": number(score, 6),
            "per_joint": [
                {"joint": joint, "z": number(z[j]), "band_ratio": number(band_ratio[j])}
                for j, joint in enumerate(self.spec.joints)
            ],
            "likely_joint": (
                self.spec.joints[int(magnitude.argmax())] if magnitude.max() >= 0 else None
            ),
            "ood": {
                "embedding": number(ood["embedding"]),
                "command_novelty": number(ood["command_novelty"]),
                "threshold": self._ood_threshold,
            },
            "epistemic": {
                "disagreement": number(disagreement),
                "threshold": self._disagreement,
                "members": members,
            },
            "provenance": dict(self._provenance),
        }


def load(model_path: str | pathlib.Path, settings_path: str | pathlib.Path) -> Scorer:
    """Load a scorer for an exported Biscuit model. The one place to swap runtimes."""
    model, settings = pathlib.Path(model_path), pathlib.Path(settings_path)
    for path in (model, settings):
        if not path.is_file():
            raise FileNotFoundError(f"Biscuit model file not found: {path}")
    return OnnxScorer(model, settings)
