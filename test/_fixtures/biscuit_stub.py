"""A stub Biscuit scorer for the biscuit_surprise tests, behind the gate's `Scorer` protocol.

It reads a stub bundle directory written by `test._fixtures.biscuit`: ``forecaster.onnx``
(inputs ``readings``, ``commands``, ``future_commands``; outputs ``mean`` and ``std`` of
the next K readings, ``[batch, members, K, joints]``), ``alarm_settings.json`` and a
``bundle.json`` pinning both by sha256. Like Biscuit's runtime it refuses changed files,
reports ``provenance.model_sha256`` as the sha256 of ``bundle.json`` and calls a step
``stale_input`` when any reading in its H + K window is missing or older than
``max_reading_age_s``. Its ``score`` is a stand-in for Biscuit's classifier head: the
two-sided normal probability of the largest per-joint |z|.
"""

import collections
import hashlib
import json
import math
import pathlib
import re
from typing import Any

import numpy as np
import onnxruntime

from bagel_mcp.pipeline.biscuit.runtime import SCHEMA, ModelSpec

SETTINGS_SCHEMA = "biscuit.alarm_settings/0"
REQUIRED_INPUTS = ("readings", "commands", "future_commands")
_WHOLE_STEP_TOLERANCE = 1e-6
_SINGLE_MODEL_RANK = 3
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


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

    def __init__(self, bundle: pathlib.Path) -> None:
        """Load the stub bundle's model and alarm settings."""
        model_path, settings_path = bundle / "forecaster.onnx", bundle / "alarm_settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        self.spec = _spec(settings)
        joints = len(self.spec.joints)
        provenance = settings.get("provenance") or {}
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
        self._max_age = _positive(settings, "max_reading_age_s")
        self._provenance = {
            "model_sha256": _sha256(bundle / "bundle.json"),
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
        window = np.concatenate([past, future], axis=1)
        # Stale input (as Biscuit): a reading in the H + K window is missing or too old.
        usable = np.isfinite(readings[window]).all(axis=1) & (
            reading_age[window] <= self._max_age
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
        actual = readings[future]
        return {
            "mean": mean,
            "std": std,
            "embedding": out.get("embedding"),
            "actual": actual,
            "usable": usable,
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


def load(bundle_dir: str | pathlib.Path) -> OnnxScorer:
    """Load the stub bundle, refusing files that differ from its bundle.json."""
    bundle = pathlib.Path(bundle_dir)
    manifest = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    for name, digest in manifest["files_sha256"].items():
        if _sha256(bundle / name) != digest:
            raise ValueError(f"{bundle / name} differs from bundle.json")
    return OnnxScorer(bundle)
