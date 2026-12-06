"""Taxel sensors (XELA uSkin, Contactile PapillArray): config, reader, detector.

Runs on the committed SYNTHETIC fixtures (see test/tactile/synthetic_taxels.py) and on
hand-built arrays. Needs no OpenCV: the taxel path is numpy and the MCAP decoders.
"""

import pathlib
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError

from bagel_mcp.tactile import schema
from bagel_mcp.tactile.calibration import Calibration, CalibrationStore, calibrate
from bagel_mcp.tactile.config import SensorMapping, TactileConfig, TaxelModelConfig
from bagel_mcp.tactile.logs import McapLog
from bagel_mcp.tactile.taxel_analyze import resolve_taxel_topics
from bagel_mcp.tactile.taxel_detect import TaxelDetector, release_windows
from bagel_mcp.tactile.taxels import (
    UnsupportedTaxelMessageError,
    iter_taxel_frames,
    papillarray_frame,
    xela_frames,
)
from test.tactile import synthetic_taxels as synth

# ---- config ---------------------------------------------------------------------


def test_taxel_models_validate_as_taxel() -> None:
    config = TactileConfig.load()
    xela = config.model("xela_uskin")
    assert isinstance(xela, TaxelModelConfig)
    assert (xela.source.format, xela.source.signal) == ("xela_sensstream", "taxels")
    assert config.model("papillarray").source.signal == "force"
    tuned = TactileConfig.load(overrides={"PA-1": {"slip": {"rate_thresh": 2.5}}})
    assert tuned.for_unit("papillarray", "PA-1").slip.rate_thresh == 2.5
    assert tuned.for_unit("papillarray", "PA-2").slip.rate_thresh == 1.0


def test_taxel_signal_must_fit_the_format() -> None:
    with pytest.raises(ValidationError, match="signal"):
        TactileConfig.load(model_overrides={"papillarray": {"source": {"signal": "taxels"}}})
    with pytest.raises(ValidationError):
        TactileConfig.load(model_overrides={"xela_uskin": {"contact": {"typo": 1}}})


def test_tasks_refuse_the_other_kind() -> None:
    from bagel_mcp.pipeline.tasks.reduce.tactile_taxels import ReduceTactileTaxels

    with pytest.raises(ValueError, match="camera-based"):
        ReduceTactileTaxels(sensors=[{"topic": "/d", "sensor_model": "digit", "sensor_id": "d"}])
    pytest.importorskip("cv2")
    from bagel_mcp.pipeline.tasks.reduce.tactile import ReduceTactile

    with pytest.raises(ValueError, match="tactile_taxels"):
        ReduceTactile(sensors=[{"topic": "/x", "sensor_model": "xela_uskin", "sensor_id": "x"}])


# ---- reader ---------------------------------------------------------------------


def test_fixtures_are_committed() -> None:
    assert synth.XELA_FIXTURE.exists(), "run: uv run python -m test.tactile.synthetic_taxels"
    assert synth.PAPILLARRAY_FIXTURE.exists()


def test_xela_ros2_frames_come_from_the_embedded_schema() -> None:
    sources = {"/xServTopic": ("xela_sensstream", "taxels")}
    frames = list(iter_taxel_frames(McapLog([synth.XELA_FIXTURE]), sources))
    n_messages = int(synth.DURATION_S * synth.XELA_HZ)
    assert len(frames) == 2 * n_messages  # two sensors per SensStream
    assert {f.sensor_pos for f in frames} == {1, 2}
    assert {f.values.shape for f in frames} == {(16, 3)}  # taxel count from the data
    first = frames[0]
    assert first.frame_index == 0 and frames[2].frame_index == 1
    assert first.timestamp_ns == first.log_time_ns == synth.START_NS  # no header: log time
    assert first.vendor == {"vendor_time_ns": synth.START_NS}
    assert abs(first.values[0, 2] - synth.XELA_BASE[2]) < 10 * synth.XELA_NOISE


def test_papillarray_ros1_frames_and_vendor_flags() -> None:
    sources = {"/hub_0/sensor_0": ("papillarray_sensorstate", "force")}
    frames = list(iter_taxel_frames(McapLog([synth.PAPILLARRAY_FIXTURE]), sources))
    assert len(frames) == int(synth.DURATION_S * synth.PAPILLARRAY_HZ)
    assert {f.values.shape for f in frames} == {(9, 3)}
    assert frames[0].sensor_pos is None
    assert frames[1].timestamp_ns - frames[0].timestamp_ns == synth.SECOND // synth.PAPILLARRAY_HZ
    idle, sliding = frames[0], frames[round(3.2 * synth.PAPILLARRAY_HZ)]
    assert idle.vendor["vendor_contact"] is False and idle.vendor["vendor_slip"] is False
    assert sliding.vendor["vendor_contact"] is True and sliding.vendor["vendor_slip"] is True
    assert sliding.vendor["vendor_slip_state_max"] == 3
    assert sliding.vendor["vendor_time_ns"] == 3_200_000_000
    displacement = list(
        iter_taxel_frames(
            McapLog([synth.PAPILLARRAY_FIXTURE]),
            {"/hub_0/sensor_0": ("papillarray_sensorstate", "displacement")},
        )
    )
    ratio = displacement[800].values[4, 2] / frames[800].values[4, 2]
    assert ratio == pytest.approx(synth.PAPILLARRAY_COMPLIANCE, rel=1e-4)


def _pillar(**fields: float) -> SimpleNamespace:
    return SimpleNamespace(in_contact=False, slip_state=-2, **fields)


def test_papillarray_lower_case_ros2_port_fields() -> None:
    msg = SimpleNamespace(
        pillars=[_pillar(fx=0.1, fy=0.2, fz=1.0, dx=0, dy=0, dz=0)],
        is_contact=True,
        tus=5,
    )
    values, vendor = papillarray_frame(msg, "force")
    assert values[0].tolist() == pytest.approx([0.1, 0.2, 1.0])
    assert vendor["vendor_contact"] is True and vendor["vendor_time_ns"] == 5000


def test_vendor_slip_needs_the_vendors_slip_detection_running() -> None:
    pillar = _pillar(fx=0.0, fy=0.0, fz=1.0, dx=0, dy=0, dz=0)
    pillar.slip_state = 3
    msg = SimpleNamespace(pillars=[pillar], is_contact=True, tus=0, is_sd_active=False)
    assert papillarray_frame(msg, "force")[1]["vendor_slip"] is False
    msg.is_sd_active = True
    assert papillarray_frame(msg, "force")[1]["vendor_slip"] is True


def test_keep_filter_drops_rowless_messages_only_for_taxel_results() -> None:
    from bagel_mcp.tactile.logs import _KeepFilter

    vision = SimpleNamespace(kept_frames=set(), log_times={("/t", 0): 5})
    keep = _KeepFilter({"/t"}, vision, False)
    assert keep.keep("/t", 5) is False
    with pytest.raises(RuntimeError, match="order changed"):
        keep.keep("/t", 6)  # no row on the camera path: still an error
    taxel = SimpleNamespace(**vars(vision), drops_rowless_messages=True)
    keep = _KeepFilter({"/t"}, taxel, False)
    assert keep.keep("/t", 5) is False and keep.keep("/t", 6) is False


def test_wrong_layout_and_empty_forces_are_explained() -> None:
    with pytest.raises(UnsupportedTaxelMessageError, match="SensStream"):
        list(xela_frames(SimpleNamespace(pillars=[]), "taxels"))
    with pytest.raises(UnsupportedTaxelMessageError, match="SensorState"):
        papillarray_frame(SimpleNamespace(sensors=[]), "force")
    sensor = SimpleNamespace(sensor_pos=1, time=0.0, taxels=[], forces=[])
    with pytest.raises(UnsupportedTaxelMessageError, match="server computes"):
        list(xela_frames(SimpleNamespace(sensors=[sensor]), "forces"))
    sources = {"/robot/status": ("xela_sensstream", "taxels")}
    with pytest.raises(UnsupportedTaxelMessageError, match="/robot/status"):
        list(iter_taxel_frames(McapLog([synth.XELA_FIXTURE]), sources))


def test_resolve_taxel_topics_templates_sensor_pos_and_regex_groups() -> None:
    mapping = SensorMapping(
        topic_regex=r"/(?P<side>left|right)/xServTopic",
        sensor_model="xela_uskin",
        sensor_id="xela_{side}_{sensor_pos}",
        finger_id="{side}",
    )
    topics = resolve_taxel_topics(["/left/xServTopic", "/other"], [mapping])
    assert list(topics) == ["/left/xServTopic"]
    with pytest.raises(ValueError, match="match no topic"):
        resolve_taxel_topics(["/other"], [mapping])
    assert topics["/left/xServTopic"].ids(3) == ("xela_left_3", "left")
    with pytest.raises(ValueError, match="XELA only"):
        topics["/left/xServTopic"].ids(None)


# ---- detector -------------------------------------------------------------------


def _detector(config: TaxelModelConfig, n: int = 4, sigma: float = 1.0) -> TaxelDetector:
    rng = np.random.default_rng(0)
    idle = rng.normal(0.0, sigma, (50, n, 3)).astype(np.float32)
    cal = calibrate(
        idle,
        sensor_id="u",
        sensor_model="m",
        sensor_kind="taxel",
        method="median_first_n",
        n_reference_frames=50,
        sigma_floor=sigma,
    )
    return TaxelDetector(config, cal)


def _unit_config(**slip: float) -> TaxelModelConfig:
    block = TactileConfig.load()._models["papillarray"]
    block = {
        **block,
        "contact": {"k_sigma": 4.0, "on_thresh": 0.2, "off_thresh": 0.1, "m_on": 2, "m_off": 2},
        "slip": {"window_frames": 2, "rate_thresh": 50.0, "m_slip": 2, **slip},
    }
    return TaxelModelConfig.model_validate(block)


def test_detector_contact_hysteresis_and_slip_from_shear_rate() -> None:
    detector = _detector(_unit_config())
    ms = []
    for i in range(30):
        frame = np.zeros((4, 3), np.float32)
        if 5 <= i < 25:
            frame[:2, 2] = 20.0  # two of four taxels pressed: score 0.5
        if 12 <= i < 18:
            frame[:2, 0] = 10.0 * (i - 11)  # shear rising 10 units/frame = 1000 units/s
        ms.append(detector.update(frame, i * 10_000_000))
    states = [m.contact_state for m in ms]
    assert states.index(True) == 6  # m_on = 2: flips on the frame completing the run
    assert not any(states[:6]) and not any(states[27:])
    assert ms[10].contact_taxels == 2 and ms[10].contact_score == pytest.approx(0.5)
    assert ms[10].normal_force_max == pytest.approx(20.0, abs=5.0)
    slips = [i for i, m in enumerate(ms) if m.slip_flag]
    # Shear changes from frame 12 to the drop at 18; the window (2) trails it by 2 frames.
    assert slips and slips[0] >= 13 and max(slips) <= 20
    assert all(ms[i].contact_state for i in slips)  # slip only inside contact
    assert ms[0].shear_x_mean is None  # no contact taxels, no shear mean


def test_release_window_covers_the_unloading_and_the_m_off_frames() -> None:
    #        idle  press     hold          unloading         off
    state = [False] * 2 + [True] * 12 + [False] * 3
    normal = [0, 0, 5, 10, 10, 10, 10, 10, 10, 10, 8, 6, 4, 2, 1, 0, 0]
    # m_off = 2: frames 12..13 are the sub-threshold run; the load falls from frame 10.
    assert release_windows(state, normal, window_frames=1, m_off=2) == [(10, 13)]
    # A contact still open at the end has no release window.
    assert release_windows([False, True, True], [0, 5, 4], window_frames=1, m_off=2) == []
    # Flat load: only the m_off frames.
    flat = [0] + [10] * 6 + [0]
    assert release_windows([False] + [True] * 6 + [False], flat, 1, 3) == [(5, 6)]


def test_shear_rate_compares_exactly_window_frames_back() -> None:
    """window_frames: 1 means this frame against the previous one, not two back."""
    detector = _detector(_unit_config(window_frames=1, rate_thresh=50.0, m_slip=1))
    rates = []
    for i in range(12):
        frame = np.zeros((4, 3), np.float32)
        frame[:2, 2] = 20.0  # steady contact on two taxels
        frame[:2, 0] = 10.0 * (i % 2)  # shear alternates 0, 10, 0, ... every 10 ms
        rates.append(detector.update(frame, i * 10_000_000).shear_rate)
    # From the second frame on, each frame differs from the previous by 10 units in 10 ms.
    assert all(r == pytest.approx(1000.0, rel=0.05) for r in rates[2:]), rates


def test_detector_refuses_a_changed_taxel_count() -> None:
    detector = _detector(_unit_config())
    with pytest.raises(ValueError, match="taxel count"):
        detector.update(np.zeros((5, 3), np.float32), 0)


def test_taxel_calibration_round_trip_has_no_png(tmp_path: pathlib.Path) -> None:
    cal = Calibration(
        sensor_id="xela/1",
        sensor_model="xela_uskin",
        sensor_kind="taxel",
        created_at_ns=1,
        n_reference_frames=50,
        method="median_first_n",
        global_noise_sigma=1.0,
        reference=np.ones((16, 3), np.float32),
        noise_sigma=np.ones((16, 3), np.float32),
        settings={"n_taxels": 16},
    )
    store = CalibrationStore(tmp_path)
    saved = store.save(cal)
    assert saved.reference_frame_path is None
    assert (tmp_path / saved.reference_array_path).exists()
    loaded = store.load("xela/1")
    assert loaded is not None and loaded.reference.shape == (16, 3)
    assert loaded.settings == {"n_taxels": 16}


def test_taxel_frames_schema_round_trip(tmp_path: pathlib.Path) -> None:
    row = {
        "timestamp_ns": 1,
        "sensor_id": "s",
        "sensor_model": "papillarray",
        "source_topic": "/t",
        "frame_index": 0,
        "n_taxels": 9,
        "normal_force_sum": 1.0,
        "normal_force_max": 0.5,
        "contact_score": 0.0,
        "contact_state": False,
        "contact_taxels": 0,
        "slip_flag": False,
    }
    table = schema.table([row], schema.TACTILE_TAXEL_FRAMES)
    pq.write_table(table, tmp_path / "t.parquet")
    back = pq.read_table(tmp_path / "t.parquet")
    assert back.schema.equals(schema.TACTILE_TAXEL_FRAMES)
    assert back.column("vendor_slip").to_pylist() == [None]
    assert "sensor_kind" not in schema.TACTILE_TAXEL_FRAMES.names
    assert pa.types.is_int32(schema.TACTILE_EVENTS.field("peak_contact_taxels").type)


# ---- NL recipe and example ------------------------------------------------------


def test_taxel_recipe_is_discovered_and_example_uses_the_task() -> None:
    import yaml

    from bagel_mcp.agent.capabilities import list_capabilities

    by_name = {c["name"]: c for c in list_capabilities()}
    assert "compose/tactile_taxels_reduce" in by_name
    text = pathlib.Path("bagel_mcp/agent/compose/tactile_taxels_reduce.poml").read_text("utf-8")
    for step in (
        "bagel_mcp.pipeline.tasks.reduce.tactile_taxels",
        "xela_uskin",
        "papillarray",
        "{sensor_pos}",
        "idle fraction",
        "never used in",
        "preview_pipeline",
    ):
        assert step in text, step
    example = pathlib.Path("pipelines/tactile_taxels_reduce.yaml")
    if not example.exists():  # inside an image
        return
    config = yaml.safe_load(example.read_text("utf-8"))
    assert config["tasks"][0]["module"] == "bagel_mcp.pipeline.tasks.reduce.tactile_taxels"


def test_taxel_recipe_previews_and_confirms_before_writing() -> None:
    """Preview-first reduction (AGENTS.md): dry run, report, confirm, then run."""
    text = pathlib.Path("bagel_mcp/agent/compose/tactile_taxels_reduce.poml").read_text("utf-8")
    preview = text.index("call `preview_pipeline`")
    report = text.index("detected_events")
    kept = text.index("kept_seconds")
    confirm = text.index("Only now ask for confirmation")
    run = text.index("bagel-run")
    assert preview < report < confirm < run
    assert preview < kept < confirm
    assert "calibration" in text[preview:confirm]
