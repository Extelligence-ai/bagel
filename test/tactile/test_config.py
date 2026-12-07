"""Per-model defaults, per-unit overrides and the topic -> sensor mapping."""

import pytest
from pydantic import ValidationError

from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics


def test_defaults_cover_every_model_with_sensor_kind() -> None:
    config = TactileConfig.load()
    assert config.model_names == [
        "digit",
        "gelsight_markers",
        "gelsight_mini",
        "papillarray",
        "xela_uskin",
    ]
    for name in ("digit", "gelsight_markers", "gelsight_mini"):
        assert config.model(name).sensor_kind == "vision"
    for name in ("papillarray", "xela_uskin"):
        assert config.model(name).sensor_kind == "taxel"
    assert config.pre_seconds == pytest.approx(0.2)
    assert config.post_seconds == pytest.approx(0.2)


def test_unit_override_only_changes_that_unit() -> None:
    config = TactileConfig.load(overrides={"D20001": {"contact": {"k_sigma": 6.0}}})
    assert config.for_unit("digit", "D20001").contact.k_sigma == 6.0
    assert config.for_unit("digit", "D20002").contact.k_sigma == 4.0
    assert config.for_unit("digit", "D20001").contact.on_thresh == 0.01


def test_model_override_and_validation() -> None:
    config = TactileConfig.load(model_overrides={"digit": {"slip": {"slip_thresh": 0.9}}})
    assert config.model("digit").slip.slip_thresh == 0.9
    assert config.model("gelsight_mini").slip.slip_thresh == 0.5
    with pytest.raises(ValidationError):
        TactileConfig.load(model_overrides={"digit": {"contact": {"off_thresh": 0.5}}})
    with pytest.raises(ValidationError):
        TactileConfig.load(model_overrides={"digit": {"contact": {"typo": 1}}})
    with pytest.raises(ValueError, match="Unknown sensor_model"):
        TactileConfig.load().model("xela")


def test_mapping_by_topic_and_templated_regex() -> None:
    mappings = [
        SensorMapping(topic="/gs/image", sensor_model="gelsight_mini", sensor_id="GS123"),
        SensorMapping(
            topic_regex=r"/digit_(?P<side>left|right)/image_raw",
            sensor_model="digit",
            sensor_id="digit_{side}",
            finger_id="{side}",
        ),
    ]
    resolved = resolve_topics(
        ["/gs/image", "/digit_left/image_raw", "/digit_right/image_raw", "/camera/rgb"], mappings
    )
    assert set(resolved) == {"/gs/image", "/digit_left/image_raw", "/digit_right/image_raw"}
    assert resolved["/digit_right/image_raw"].sensor_id == "digit_right"
    assert resolved["/digit_right/image_raw"].finger_id == "right"
    assert resolved["/gs/image"].finger_id is None


def test_mapping_refuses_ambiguity() -> None:
    with pytest.raises(ValidationError):
        SensorMapping(sensor_model="digit", sensor_id="a")  # no selector
    with pytest.raises(ValueError, match="more than one"):
        resolve_topics(
            ["/t"],
            [
                SensorMapping(topic="/t", sensor_model="digit", sensor_id="a"),
                SensorMapping(topic_regex="/.*", sensor_model="digit", sensor_id="b"),
            ],
        )
    with pytest.raises(ValueError, match="own id"):
        resolve_topics(
            ["/a", "/b"], [SensorMapping(topic_regex="/.", sensor_model="digit", sensor_id="same")]
        )


def test_config_blocks_are_optional_and_validated() -> None:
    config = TactileConfig.load()
    modes = {
        name: config.model(name).baseline.mode
        for name in config.model_names
        if config.model(name).sensor_kind == "vision"
    }
    assert modes == {
        "digit": "static",
        "gelsight_mini": "static",
        "gelsight_markers": "time_local",
    }
    assert config.model("gelsight_markers").preprocess.highpass_sigma > 0
    assert config.model("gelsight_mini").preprocess.highpass_sigma == 0
    raw = TactileConfig.load()._models["digit"]
    legacy = {k: v for k, v in raw.items() if k not in ("motion", "baseline")}
    legacy["preprocess"] = {"blur_ksize": 5}
    old = TactileConfig({"old": legacy})
    assert old.model("old").baseline is None and old.model("old").preprocess.highpass_sigma == 0
    with pytest.raises(ValidationError, match="motion block"):
        TactileConfig({"bad": {**legacy, "baseline": {**raw["baseline"], "mode": "time_local"}}})
    with pytest.raises(ValidationError, match="quiet_thresh"):
        TactileConfig.load(model_overrides={"digit": {"motion": {"quiet_thresh": 0.5}}})
