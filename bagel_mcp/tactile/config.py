"""Tactile detector configuration: per-model defaults, per-unit overrides, topic mapping.

Every threshold comes from ``defaults.yaml`` (one block per sensor model) and can be
overridden per unit by ``sensor_id``. Sensors are identified by an explicit mapping
from topic name (or regex) to sensor model and unit, never by guessing from the data.
"""

from __future__ import annotations

import copy
import pathlib
import re
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULTS_FILE = pathlib.Path(__file__).with_name("defaults.yaml")

# vision: camera-based gels (GelSight, DIGIT). taxel: per-cell 3-axis arrays (XELA
# uSkin, Contactile PapillArray); see TaxelModelConfig.
SensorKind = Literal["vision", "taxel"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CalibrationConfig(_Strict):
    """How the no-contact reference is built."""

    method: Literal["median_first_n", "lowest_variance_window"]
    n_reference_frames: int = Field(gt=0)
    search_seconds: float = Field(gt=0)
    max_search_frames: int = Field(gt=0)
    sigma_floor: float = Field(ge=0)


class PreprocessConfig(_Strict):
    """Image preprocessing before scoring."""

    blur_ksize: int = Field(ge=0)
    # Optional so model blocks written before it stay valid; absent or 0 disables.
    highpass_sigma: float = Field(default=0.0, ge=0)

    @model_validator(mode="after")
    def _odd(self) -> PreprocessConfig:
        if self.blur_ksize and self.blur_ksize % 2 == 0:
            raise ValueError("blur_ksize must be odd (or 0 to disable)")
        return self


class ContactConfig(_Strict):
    """Contact scoring and hysteresis."""

    k_sigma: float = Field(gt=0)
    open_ksize: int = Field(ge=0)
    on_thresh: float = Field(gt=0, le=1)
    off_thresh: float = Field(ge=0, le=1)
    m_on: int = Field(gt=0)
    m_off: int = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> ContactConfig:
        if self.off_thresh > self.on_thresh:
            raise ValueError("off_thresh must not exceed on_thresh")
        return self


class FarnebackConfig(_Strict):
    """``cv2.calcOpticalFlowFarneback`` parameters."""

    pyr_scale: float = Field(gt=0, lt=1)
    levels: int = Field(gt=0)
    winsize: int = Field(gt=0)
    iterations: int = Field(gt=0)
    poly_n: int = Field(gt=0)
    poly_sigma: float = Field(gt=0)


class SlipConfig(_Strict):
    """Slip detection from dense flow inside the contact region."""

    slip_thresh: float = Field(ge=0)
    m_slip: int = Field(gt=0)
    farneback: FarnebackConfig


class DriftConfig(_Strict):
    """Optional EMA update of the reference during confirmed idle."""

    enabled: bool
    alpha: float = Field(gt=0, lt=1)


class MotionConfig(_Strict):
    """Frame-to-frame change (temporal difference) inside the gel area.

    ``motion_score`` = fraction of gel-area pixels with
    ``|frame_t - frame_(t - lag)| > k_sigma * sigma_pixel`` after the morphological
    open, where ``frame_(t - lag)`` is the newest frame at least ``lag_seconds`` old.
    """

    k_sigma: float = Field(gt=0)
    lag_seconds: float = Field(gt=0)
    max_lag_frames: int = Field(gt=0)
    border_frac: float = Field(ge=0, lt=0.5)
    onset_thresh: float = Field(gt=0, le=1)
    quiet_thresh: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _ordered(self) -> MotionConfig:
        if self.quiet_thresh > self.onset_thresh:
            raise ValueError("motion quiet_thresh must not exceed onset_thresh")
        return self


class BaselineConfig(_Strict):
    """Which no-contact reference contact is scored against.

    ``static``: the unit's stored reference for the whole run (plus the optional EMA
    drift update on idle frames). ``time_local``: the stored reference only to start;
    it is re-taken from the gel's quiet idle frames after every motion episode, contact
    may start only shortly after a motion onset, and a quiet spell after motion whose
    score has fallen well below the touch's peak ends the contact.
    """

    mode: Literal["static", "time_local"]
    quiet_seconds: float = Field(gt=0)
    onset_seconds: float = Field(gt=0)
    release_quiet_seconds: float = Field(ge=0)
    release_ratio: float = Field(gt=0, lt=1)
    touch_guard_ratio: float = Field(gt=0, le=1)
    guard_max_region_frac: float = Field(gt=0, le=1)


class ModelConfig(_Strict):
    """All thresholds for one sensor model (or one unit after overrides)."""

    sensor_kind: SensorKind
    calibration: CalibrationConfig
    preprocess: PreprocessConfig
    contact: ContactConfig
    slip: SlipConfig
    drift: DriftConfig
    # Optional so a model block written before the time-local baseline (or a taxel
    # block, which has no frames to difference) stays valid; absent means static.
    motion: MotionConfig | None = None
    baseline: BaselineConfig | None = None

    @model_validator(mode="after")
    def _time_local_needs_motion(self) -> ModelConfig:
        if self.baseline is not None and self.baseline.mode == "time_local" and self.motion is None:
            raise ValueError("baseline mode time_local needs a motion block")
        return self


class TaxelSourceConfig(_Strict):
    """Which message layout a taxel model reads and which per-taxel signal it uses.

    ``xela_sensstream``: XELA ROS server ``SensStream`` (one message carries every
    sensor on the bus, told apart by ``sensor_pos``); ``signal: taxels`` reads the raw
    per-taxel x, y, z, ``signal: forces`` the server's calculated forces (empty unless
    the server computes them). ``papillarray_sensorstate``: Contactile
    ``SensorState``, one message per sensor; ``signal: force`` reads per-pillar
    fX/fY/fZ (N), ``signal: displacement`` dX/dY/dZ (mm). Z is the normal axis.
    """

    format: Literal["xela_sensstream", "papillarray_sensorstate"]
    signal: Literal["taxels", "forces", "force", "displacement"]

    @model_validator(mode="after")
    def _signal_fits(self) -> TaxelSourceConfig:
        allowed = {
            "xela_sensstream": {"taxels", "forces"},
            "papillarray_sensorstate": {"force", "displacement"},
        }[self.format]
        if self.signal not in allowed:
            raise ValueError(f"signal for {self.format} must be one of {sorted(allowed)}")
        return self


class TaxelContactConfig(_Strict):
    """Per-taxel activity and the contact hysteresis (score = active taxels / taxels)."""

    k_sigma: float = Field(gt=0)
    on_thresh: float = Field(gt=0, le=1)
    off_thresh: float = Field(ge=0, le=1)
    m_on: int = Field(gt=0)
    m_off: int = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> TaxelContactConfig:
        if self.off_thresh > self.on_thresh:
            raise ValueError("off_thresh must not exceed on_thresh")
        return self


class TaxelSlipConfig(_Strict):
    """Slip from the rate of change of shear over the contact taxels."""

    window_frames: int = Field(gt=0)  # m: shear change measured over this many frames
    rate_thresh: float = Field(ge=0)  # signal units per second
    m_slip: int = Field(gt=0)


class TaxelModelConfig(_Strict):
    """All thresholds for one taxel sensor model (or one unit after overrides).

    Taxel counts and layouts are never configured: they come from each message.
    """

    sensor_kind: Literal["taxel"]
    source: TaxelSourceConfig
    calibration: CalibrationConfig
    contact: TaxelContactConfig
    slip: TaxelSlipConfig


class SensorMapping(_Strict):
    """Map a topic (exact name or regex) to a sensor model and unit.

    ``sensor_id`` should be the unit's serial when known; it keys the stored
    calibration, so two units must never share one.
    """

    sensor_model: str
    sensor_id: str = Field(min_length=1)
    topic: str | None = None
    topic_regex: str | None = None
    finger_id: str | None = None

    @model_validator(mode="after")
    def _one_selector(self) -> SensorMapping:
        if (self.topic is None) == (self.topic_regex is None):
            raise ValueError("give exactly one of 'topic' or 'topic_regex'")
        if self.topic_regex is not None:
            re.compile(self.topic_regex)
        return self

    def matches(self, topic: str) -> bool:
        """Whether this mapping claims ``topic``."""
        if self.topic is not None:
            return topic == self.topic
        return re.fullmatch(self.topic_regex or "", topic) is not None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


class TactileConfig:
    """Resolved configuration: model defaults merged with per-unit overrides."""

    def __init__(
        self,
        models: dict[str, dict[str, Any]],
        overrides: dict[str, dict[str, Any]] | None = None,
        opencv_threads: int = 1,
        pre_seconds: float = 0.0,
        post_seconds: float = 0.0,
    ) -> None:
        """Validate every model block up front (overrides are checked per unit)."""
        self._models = models
        self._overrides = overrides or {}
        self.opencv_threads = opencv_threads
        if pre_seconds < 0 or post_seconds < 0:
            raise ValueError("reduction pre_seconds / post_seconds must be non-negative")
        self.pre_seconds = pre_seconds
        self.post_seconds = post_seconds
        for name in models:
            self.model(name)

    @classmethod
    def load(
        cls,
        model_overrides: dict[str, dict[str, Any]] | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
    ) -> TactileConfig:
        """Load the bundled defaults, with per-model and per-unit overrides on top.

        ``model_overrides`` may also add a new model block (a full one, with every key).
        """
        raw = yaml.safe_load(DEFAULTS_FILE.read_text(encoding="utf-8"))
        raw["models"] = _deep_merge(raw["models"], model_overrides or {})
        reduction = raw.get("reduction", {})
        return cls(
            raw["models"],
            overrides,
            opencv_threads=int(raw.get("runtime", {}).get("opencv_threads", 1)),
            pre_seconds=float(reduction.get("pre_seconds", 0.0)),
            post_seconds=float(reduction.get("post_seconds", 0.0)),
        )

    @property
    def model_names(self) -> list[str]:
        """Configured sensor models."""
        return sorted(self._models)

    def model(self, sensor_model: str) -> ModelConfig | TaxelModelConfig:
        """Return the defaults for a sensor model (taxel blocks validate as taxel)."""
        if sensor_model not in self._models:
            raise ValueError(
                f"Unknown sensor_model {sensor_model!r}; configured: {self.model_names}"
            )
        return _validate(self._models[sensor_model])

    @property
    def override_ids(self) -> list[str]:
        """The sensor_ids that have per-unit overrides."""
        return sorted(self._overrides)

    def check_overrides(self, sensor_ids: list[str]) -> None:
        """Refuse per-unit overrides keyed by a sensor_id no mapped sensor has."""
        unknown = sorted(set(self._overrides) - set(sensor_ids))
        if unknown:
            raise ValueError(
                f"overrides for unknown sensor_id(s) {unknown}; mapped sensors: "
                f"{sorted(sensor_ids)}"
            )

    def kind(self, sensor_model: str) -> SensorKind:
        """Return the sensor kind of a configured model."""
        return self.model(sensor_model).sensor_kind

    def for_unit(self, sensor_model: str, sensor_id: str) -> ModelConfig | TaxelModelConfig:
        """Return the model defaults with this unit's overrides applied."""
        self.model(sensor_model)
        merged = _deep_merge(self._models[sensor_model], self._overrides.get(sensor_id, {}))
        return _validate(merged)


def _validate(block: dict[str, Any]) -> ModelConfig | TaxelModelConfig:
    if block.get("sensor_kind") == "taxel":
        return TaxelModelConfig.model_validate(block)
    return ModelConfig.model_validate(block)


class ResolvedSensor(BaseModel):
    """One topic's sensor identity after mapping."""

    model_config = ConfigDict(frozen=True)
    topic: str
    sensor_model: str
    sensor_id: str
    finger_id: str | None


def resolve_topics(topics: list[str], mappings: list[SensorMapping]) -> dict[str, ResolvedSensor]:
    """Assign each topic at most one sensor; ambiguity is an error, never a guess.

    Every mapping must match at least one of ``topics`` (the log's image topics): a
    typo would otherwise leave that sensor's frames unreduced, passed through as if
    they were not tactile.

    A regex mapping may template ``sensor_id`` / ``finger_id`` with its named
    groups, e.g. ``topic_regex: "/digit_(?P<side>left|right)/image_raw"`` with
    ``sensor_id: "digit_{side}"``. Two topics resolving to one sensor_id are refused:
    they would share (and corrupt) one stored calibration.
    """
    resolved: dict[str, ResolvedSensor] = {}
    for topic in topics:
        hits = [m for m in mappings if m.matches(topic)]
        if len(hits) > 1:
            raise ValueError(f"Topic {topic!r} matches more than one sensor mapping")
        if not hits:
            continue
        mapping = hits[0]
        groups: dict[str, str] = {}
        if mapping.topic_regex is not None:
            match = re.fullmatch(mapping.topic_regex, topic)
            groups = {k: v for k, v in (match.groupdict() if match else {}).items() if v}
        try:
            sensor_id = mapping.sensor_id.format(**groups)
            finger_id = mapping.finger_id.format(**groups) if mapping.finger_id else None
        except (KeyError, IndexError) as error:
            raise ValueError(
                f"sensor mapping template {error} has no matching regex group"
            ) from error
        resolved[topic] = ResolvedSensor(
            topic=topic, sensor_model=mapping.sensor_model, sensor_id=sensor_id, finger_id=finger_id
        )
    unmatched = [m for m in mappings if not any(m.matches(t) for t in topics)]
    if unmatched:
        names = [m.topic if m.topic is not None else f"regex {m.topic_regex}" for m in unmatched]
        raise ValueError(
            f"Sensor mapping(s) {names} match no image topic in this log; image topics: "
            f"{sorted(topics)}"
        )
    owners: dict[str, str] = {}
    for topic, sensor in resolved.items():
        if sensor.sensor_id in owners:
            raise ValueError(
                f"sensor_id {sensor.sensor_id!r} is mapped to both {owners[sensor.sensor_id]!r} "
                f"and {topic!r}; give each unit its own id"
            )
        owners[sensor.sensor_id] = topic
    return resolved
