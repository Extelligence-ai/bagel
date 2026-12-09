"""End to end on the committed SYNTHETIC taxel fixtures: MCAP in, reduced MCAP + Parquet out.

XELA (ROS 2, two sensors on one topic) and PapillArray (ROS 2 port layout through the
pipeline; the ROS 1 MCAP through the analysis directly, because the pipeline engine's
cadence step does not read ``ros1msg`` MCAP schemas; ROS 1 .bag and ROS 2 .db3 input is
in test_reduce_tactile_taxels_bags.py). The fixtures are
modelled, not recorded (test/tactile/synthetic_taxels.py): these tests check
behavior against the model's ground truth, and the kept fractions they see are not
reduction numbers for real sensors. No OpenCV needed.
"""

import pathlib

import pyarrow.parquet as pq
import pytest
from mcap.reader import make_reader

from bagel_mcp.pipeline import base
from bagel_mcp.tactile import schema
from test.tactile import synthetic_taxels as synth

SECOND = synth.SECOND
XELA_SENSORS = [
    {
        "topic": "/xServTopic",
        "sensor_model": "xela_uskin",
        "sensor_id": "XELA-L-{sensor_pos}",
        "finger_id": "left",
    }
]
PAPILLARRAY_SENSORS = [
    {"topic": "/hub_0/sensor_0", "sensor_model": "papillarray", "sensor_id": "PTS-0042"}
]


def _run(fixture: pathlib.Path, sensors: list[dict], **args: object) -> dict[str, pathlib.Path]:
    config = {
        "name": "tactile_taxels",
        "site": "lab",
        "asset": "gripper",
        "path": str(fixture),
        "allow_failure": False,
        "cadence": {"topic": "/robot/status", "when": "once_at_end"},
        "tasks": [
            {
                "module": "bagel_mcp.pipeline.tasks.reduce.tactile_taxels",
                "args": {"sensors": sensors, **args},
            }
        ],
    }
    produced = base.Pipeline.build(config).run_all()
    out = {p.name.split(".")[-2]: p for p in produced if p.suffix == ".parquet"}
    out["mcap"] = produced[0]  # the reduced log comes first
    return out


def _messages(path: pathlib.Path) -> list[tuple[str, str, str, int, bytes]]:
    with open(path, "rb") as stream:
        return [
            (channel.topic, schema.name, channel.message_encoding, message.log_time, message.data)
            for schema, channel, message in make_reader(stream).iter_messages(log_time_order=True)
        ]


def _at(seconds: float) -> int:
    return synth.START_NS + round(seconds * SECOND)


def _check_events(events: list[dict], sensor_id: str, phase: synth.Phase) -> None:
    mine = [e for e in events if e["sensor_id"] == sensor_id]
    assert all(e["sensor_kind"] == "taxel" for e in mine)
    contacts = [e for e in mine if e["event_type"] == "contact"]
    slips = [e for e in mine if e["event_type"] == "slip"]
    releases = [e for e in mine if e["event_type"] == "release"]
    assert len(contacts) == 1 and len(releases) == 1, sensor_id
    contact = contacts[0]
    assert _at(phase.press) <= contact["t_start_ns"] <= _at(phase.hold)
    assert _at(phase.release) <= contact["t_end_ns"] <= _at(phase.lifted + 0.1)
    # Exactly one slip: the slide, starting within 0.1 s of the tangential load. The
    # clean release (shear unloading with the normal force) must not read as slip.
    assert len(slips) == 1, (sensor_id, [(s["t_start_ns"], s["t_end_ns"]) for s in slips])
    slip = slips[0]
    assert _at(phase.slide) <= slip["t_start_ns"] <= _at(phase.slide + 0.1)
    assert slip["t_end_ns"] <= _at(phase.slide_end + 0.15)
    assert contact["t_start_ns"] <= slip["t_start_ns"] <= slip["t_end_ns"] <= contact["t_end_ns"]
    assert slip["peak_shear_rate"] > 0
    assert contact["peak_contact_taxels"] > 0 and contact["peak_contact_area_px"] is None
    assert contact["peak_flow_mag"] is None


def test_xela_two_sensors_on_one_topic() -> None:
    out = _run(synth.XELA_FIXTURE, XELA_SENSORS)
    assert set(out) == {"mcap", "tactile_taxel_frames", "tactile_events", "tactile_calibration"}
    assert out["mcap"].suffix == ".mcap"
    frames_table = pq.read_table(out["tactile_taxel_frames"], partitioning=None)
    assert frames_table.schema.equals(schema.TACTILE_TAXEL_FRAMES)
    assert pq.read_table(out["tactile_events"], partitioning=None).schema.equals(
        schema.TACTILE_EVENTS
    )
    frames = frames_table.to_pylist()
    n_messages = int(synth.DURATION_S * synth.XELA_HZ)
    assert len(frames) == 2 * n_messages
    assert {f["sensor_id"] for f in frames} == {"XELA-L-1", "XELA-L-2"}
    assert {f["finger_id"] for f in frames} == {"left"}
    assert {f["n_taxels"] for f in frames} == {16}
    assert all(f["vendor_contact"] is None and f["vendor_slip"] is None for f in frames)
    events = pq.read_table(out["tactile_events"], partitioning=None).to_pylist()
    for pos, phase in synth.XELA_PHASES.items():
        _check_events(events, f"XELA-L-{pos}", phase)
    assert len({e["event_id"] for e in events}) == len(events)

    source, reduced = _messages(synth.XELA_FIXTURE), _messages(out["mcap"])
    assert set(reduced) <= set(source)  # raw copies: same topic, schema, encoding, bytes
    assert {m[:3] for m in reduced} == {m[:3] for m in source}
    status = [m for m in source if m[0] == "/robot/status"]
    assert [m for m in reduced if m[0] == "/robot/status"] == status
    tactile_out = [m for m in reduced if m[0] == "/xServTopic"]
    assert 0 < len(tactile_out) < n_messages
    # Idle stretch before the first press is dropped; the slide of sensor 1 is kept.
    times = {m[3] for m in tactile_out}
    assert _at(1.0) not in times and _at(2.7) in times


# A grasp whose idle start (0-1.0 s) and pressed hold (1.3-2.0 s) are equally still:
# with this seed the stillest window by a hair is the hold. A hold baseline inverted
# contact on sensor 1, so the slide was missed and the release unloading read as slip.
# Sensor 2 never slides (its tangential load would start after lift-off).
GRASP_SLIDE = synth.Phase(press=1.0, hold=1.3, slide=2.0, slide_end=2.6, release=3.0, lifted=3.3)
GRASP_NO_SLIDE = synth.Phase(press=1.0, hold=1.3, slide=3.3, slide_end=4.3, release=3.0, lifted=3.3)


def test_baseline_is_the_idle_start_not_an_equally_still_hold(tmp_path: pathlib.Path) -> None:
    fixture = synth.build_xela(
        tmp_path / "grasp.mcap", {1: GRASP_SLIDE, 2: GRASP_NO_SLIDE}, seed=20261209
    )
    out = _run(fixture, XELA_SENSORS)
    events = pq.read_table(out["tactile_events"], partitioning=None).to_pylist()
    # A real slide during sustained contact is slip, and its release is not.
    _check_events(events, "XELA-L-1", GRASP_SLIDE)
    # A clean release with no slide: one contact, one release, no slip.
    other = [e["event_type"] for e in events if e["sensor_id"] == "XELA-L-2"]
    assert other == ["contact", "release"]


# Bagelistan Review's repro: runs with no idle window before the first hold. Sensor 1
# starts pressed and slides before letting go; sensor 2 idles 0.3 s (30 messages,
# under the 50-frame window) before its grasp. The earliest-still rule of 2.5.13 to
# 2.5.17 baselined both on the hold and inverted contact.
STARTS_PRESSED = synth.Phase(
    press=-1.0, hold=-0.5, slide=0.4, slide_end=1.0, release=1.4, lifted=1.7
)
BRIEF_IDLE = synth.Phase(press=0.3, hold=0.6, slide=1.3, slide_end=1.9, release=2.3, lifted=2.6)


def test_runs_that_start_in_contact_or_idle_briefly_baseline_on_the_idle_stretch(
    tmp_path: pathlib.Path,
) -> None:
    fixture = synth.build_xela(
        tmp_path / "pressed.mcap", {1: STARTS_PRESSED, 2: BRIEF_IDLE}, seed=20261209
    )
    out = _run(fixture, XELA_SENSORS)
    events = pq.read_table(out["tactile_events"], partitioning=None).to_pylist()
    _check_events(events, "XELA-L-2", BRIEF_IDLE)
    first = [e for e in events if e["sensor_id"] == "XELA-L-1"]
    assert [e["event_type"] for e in first if e["event_type"] != "slip"] == ["contact", "release"]
    (contact,) = [e for e in first if e["event_type"] == "contact"]
    assert contact["t_start_ns"] <= _at(0.05)  # pressed from the first message
    assert _at(STARTS_PRESSED.release) <= contact["t_end_ns"] <= _at(STARTS_PRESSED.lifted + 0.1)
    (slip,) = [e for e in first if e["event_type"] == "slip"]
    assert _at(STARTS_PRESSED.slide) <= slip["t_start_ns"] <= _at(STARTS_PRESSED.slide + 0.1)


@pytest.mark.parametrize("stored_rule", [None, "earliest_within_0.5"], ids=["2.5.12", "2.5.13"])
def test_a_calibration_stored_by_an_older_window_rule_is_recomputed(
    caplog: pytest.LogCaptureFixture, stored_rule: str | None
) -> None:
    """2.5.12 (no ``window_rule``) and 2.5.13-2.5.17 calibrations may be a hold: recompute."""
    import json

    from bagel_mcp.settings import settings
    from bagel_mcp.tactile.taxel_analyze import WINDOW_RULE

    first = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)
    created = pq.read_table(first["tactile_calibration"], partitioning=None).to_pylist()[0]
    root = pathlib.Path(settings.ARTIFACT_DIRECTORY) / "tactile_calibration"
    (meta_path,) = root.glob("PTS-0042-*/calibration.json")
    meta = json.loads(meta_path.read_text())
    assert meta["settings"]["window_rule"] == WINDOW_RULE
    window = meta["window_start_index"]
    if stored_rule is None:
        del meta["settings"]["window_rule"]  # as 2.5.12 stored it
    else:
        meta["settings"]["window_rule"] = stored_rule  # as 2.5.13 to 2.5.17 stored it
    meta_path.write_text(json.dumps(meta))

    with caplog.at_level("WARNING"):
        second = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)
    assert f"older window rule ({stored_rule or 'stillest'}, now {WINDOW_RULE})" in caplog.text
    assert "recalibrating it" in caplog.text
    redone = pq.read_table(second["tactile_calibration"], partitioning=None).to_pylist()[0]
    assert redone["created_at_ns"] > created["created_at_ns"]
    meta = json.loads(meta_path.read_text())
    assert meta["settings"]["window_rule"] == WINDOW_RULE
    assert meta["window_start_index"] == window  # this run starts idle: the same window
    # A record of what was replaced, and the old calibration kept where the WARNING says.
    kept = meta["settings"]["recomputed_from"]
    assert kept["window_rule"] == stored_rule
    assert kept["created_at_ns"] == created["created_at_ns"]
    assert f"The old one is kept at {kept['kept_at']}" in caplog.text
    old_meta = json.loads((pathlib.Path(kept["kept_at"]) / "calibration.json").read_text())
    assert old_meta["created_at_ns"] == created["created_at_ns"]
    # Recomputed once: the next run reuses it.
    third = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)
    reused = pq.read_table(third["tactile_calibration"], partitioning=None).to_pylist()[0]
    assert reused["created_at_ns"] == redone["created_at_ns"]


def test_a_median_first_n_calibration_stored_by_2_5_12_is_reused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``median_first_n`` has no window rule: its 2.5.12 settings still match."""
    import json

    from bagel_mcp.settings import settings

    first_n = {"papillarray": {"calibration": {"method": "median_first_n"}}}
    first = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS, model_overrides=first_n)
    created = pq.read_table(first["tactile_calibration"], partitioning=None).to_pylist()[0]
    root = pathlib.Path(settings.ARTIFACT_DIRECTORY) / "tactile_calibration"
    (meta_path,) = root.glob("PTS-0042-*/calibration.json")
    meta = json.loads(meta_path.read_text())
    meta["settings"].pop("window_rule", None)  # as 2.5.12 stored it
    meta_path.write_text(json.dumps(meta))

    with caplog.at_level("WARNING"):
        second = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS, model_overrides=first_n)
    assert "recalibrating" not in caplog.text
    reused = pq.read_table(second["tactile_calibration"], partitioning=None).to_pylist()[0]
    assert reused["created_at_ns"] == created["created_at_ns"]


def test_papillarray_with_vendor_flags_beside_ours() -> None:
    out = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)
    frames = pq.read_table(out["tactile_taxel_frames"], partitioning=None).to_pylist()
    assert len(frames) == int(synth.DURATION_S * synth.PAPILLARRAY_HZ)
    assert {f["n_taxels"] for f in frames} == {9}
    events = pq.read_table(out["tactile_events"], partitioning=None).to_pylist()
    _check_events(events, "PTS-0042", synth.PAPILLARRAY_PHASE)
    # Vendor flags are recorded, and our flags are computed independently of them.
    assert any(f["vendor_slip"] for f in frames) and any(f["slip_flag"] for f in frames)
    disagree = [f for f in frames if f["vendor_contact"] != f["contact_state"]]
    assert disagree, "ours must not be a copy of the vendor's contact flag"
    hold = next(f for f in frames if f["timestamp_ns"] >= _at(2.5))
    assert hold["contact_state"] and hold["vendor_contact"]
    assert hold["normal_force_max"] == pytest.approx(synth.PAPILLARRAY_PRESS, abs=0.05)
    assert hold["vendor_time_ns"] == 2_500_000_000


def test_calibration_reused_by_sensor_id_and_recalibrate() -> None:
    first_out = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)
    first = pq.read_table(first_out["tactile_calibration"], partitioning=None).to_pylist()
    second = pq.read_table(
        _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)["tactile_calibration"],
        partitioning=None,
    ).to_pylist()
    assert first == second  # loaded, not recomputed
    row = first[0]
    assert row["sensor_kind"] == "taxel" and row["reference_frame_path"] is None
    # The baseline is copied next to the output; the table names the copy.
    assert (first_out["mcap"].parent / row["reference_array_path"]).exists()
    third = pq.read_table(
        _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS, recalibrate=True)[
            "tactile_calibration"
        ],
        partitioning=None,
    ).to_pylist()
    assert third[0]["created_at_ns"] > row["created_at_ns"]
    with pytest.raises(ValueError, match="recalibrate"):
        _run(
            synth.PAPILLARRAY_ROS2_FIXTURE,
            PAPILLARRAY_SENSORS,
            model_overrides={"papillarray": {"source": {"signal": "displacement"}}},
        )


def test_one_id_for_two_xela_sensors_is_refused() -> None:
    sensors = [{"topic": "/xServTopic", "sensor_model": "xela_uskin", "sensor_id": "XELA"}]
    with pytest.raises(ValueError, match="sensor_pos"):
        _run(synth.XELA_FIXTURE, sensors)


def test_drop_other_topics_and_unmapped_log() -> None:
    out = _run(synth.XELA_FIXTURE, XELA_SENSORS, drop_other_topics=True)
    assert {m[0] for m in _messages(out["mcap"])} == {"/xServTopic"}
    with pytest.raises(ValueError, match="match no topic"):
        _run(
            synth.XELA_FIXTURE,
            [{"topic": "/nope", "sensor_model": "xela_uskin", "sensor_id": "x"}],
        )


def test_ros1_papillarray_analysis_matches_ros2(tmp_path: pathlib.Path) -> None:
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig
    from bagel_mcp.tactile.logs import McapLog
    from bagel_mcp.tactile.taxel_analyze import analyze_taxels, resolve_taxel_topics

    mappings = [SensorMapping.model_validate(s) for s in PAPILLARRAY_SENSORS]
    results = []
    for i, fixture in enumerate((synth.PAPILLARRAY_FIXTURE, synth.PAPILLARRAY_ROS2_FIXTURE)):
        log = McapLog([fixture])
        topics = resolve_taxel_topics(sorted(log.topic_types()), mappings)
        store = CalibrationStore(tmp_path / str(i))
        results.append(analyze_taxels(log, topics, TactileConfig.load(), store))
    ros1, ros2 = results
    _check_events(ros1.events.to_pylist(), "PTS-0042", synth.PAPILLARRAY_PHASE)
    # Same modelled values in both encodings -> the same frames and events.
    assert ros1.frames.equals(ros2.frames)
    assert ros1.events.equals(ros2.events)
    assert ros1.kept_frames == ros2.kept_frames


def test_detection_is_repeatable(tmp_path: pathlib.Path) -> None:
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig
    from bagel_mcp.tactile.logs import McapLog
    from bagel_mcp.tactile.taxel_analyze import analyze_taxels, resolve_taxel_topics

    log = McapLog([synth.XELA_FIXTURE])
    topics = resolve_taxel_topics(
        sorted(log.topic_types()), [SensorMapping.model_validate(s) for s in XELA_SENSORS]
    )
    runs = [
        analyze_taxels(log, topics, TactileConfig.load(), CalibrationStore(tmp_path / str(i)))
        for i in range(2)
    ]
    assert runs[0].frames.equals(runs[1].frames)
    assert runs[0].events.equals(runs[1].events)


def _analyze_papillarray(fixture: pathlib.Path, store_dir: pathlib.Path):  # noqa: ANN202
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig
    from bagel_mcp.tactile.logs import McapLog
    from bagel_mcp.tactile.taxel_analyze import analyze_taxels, resolve_taxel_topics

    log = McapLog([fixture])
    topics = resolve_taxel_topics(
        sorted(log.topic_types()), [SensorMapping.model_validate(s) for s in PAPILLARRAY_SENSORS]
    )
    return analyze_taxels(log, topics, TactileConfig.load(), CalibrationStore(store_dir))


def test_stalled_header_stamps_keep_only_the_touch(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Every header stamped with one time, log time advancing: one touch, its slip."""
    fixture = synth.build_papillarray_ros2(tmp_path / "stalled.mcap", stamp=lambda _: _at(0.0))
    with caplog.at_level("WARNING"):
        result = _analyze_papillarray(fixture, tmp_path / "c")
    assert "PTS-0042: header stamps stood still" in caplog.text
    assert result.clock == "log_time"
    events = result.events.to_pylist()
    assert {e["clock"] for e in events} == {"log_time"}
    assert {r["clock"] for r in result.calibration.to_pylist()} == {"log_time"}
    # One contact with its slip (the shear rate runs on log time too), and its release.
    _check_events(events, "PTS-0042", synth.PAPILLARRAY_PHASE)
    frames = result.frames.to_pylist()
    assert {f["timestamp_ns"] for f in frames} == {_at(0.0)}  # as recorded
    assert any(f["shear_rate"] for f in frames)
    phase = synth.PAPILLARRAY_PHASE
    kept_times = sorted(result.log_times[key] for key in result.kept_frames)
    assert _at(phase.press - 0.25) <= kept_times[0] and kept_times[-1] <= _at(phase.lifted + 0.35)
    assert len(result.kept_frames) < len(frames) / 2
    tagged = [f for f in frames if f["event_id"] is not None]
    assert 0 < len(tagged) < len(frames) / 2


def test_stamps_that_go_back_are_a_regression(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Stamps jumping back 0.5 s mid-run: warned as a regression, analyzed on log time."""
    jump = _at(1.0)
    fixture = synth.build_papillarray_ros2(
        tmp_path / "back.mcap", stamp=lambda ts: ts - SECOND // 2 if ts >= jump else ts
    )
    with caplog.at_level("WARNING"):
        result = _analyze_papillarray(fixture, tmp_path / "c")
    assert "PTS-0042: header stamps went back" in caplog.text
    assert result.clock == "log_time"
    _check_events(result.events.to_pylist(), "PTS-0042", synth.PAPILLARRAY_PHASE)


def test_one_repeated_stamp_keeps_header_time(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A single duplicate stamp is below the stall tolerance: nothing changes."""
    dup, gap = _at(1.0), SECOND // synth.PAPILLARRAY_HZ
    fixture = synth.build_papillarray_ros2(
        tmp_path / "dup.mcap", stamp=lambda ts: ts - gap if dup <= ts < dup + gap else ts
    )
    with caplog.at_level("WARNING"):
        result = _analyze_papillarray(fixture, tmp_path / "c")
    # The reference is built here too, not read from the committed fixture: float
    # math (np.exp, noise) can differ in the last bit between CPUs, which would make
    # the two inputs differ for a reason that has nothing to do with the stamp.
    reference = synth.build_papillarray_ros2(tmp_path / "normal.mcap")
    normal = _analyze_papillarray(reference, tmp_path / "n")
    assert "header stamps" not in caplog.text
    assert result.clock == "header"
    assert result.events.equals(normal.events)
    assert result.kept_frames == normal.kept_frames


_SLIDE_STALLS = {
    # 80 ms of one stamp inside the slide: below the 0.1 s switch, so header time.
    "repeat_80ms": lambda ts: _at(3.0) if _at(3.0) <= ts < _at(3.08) else ts,
    # Stamps 50 ms behind from inside the slide on: also below the switch.
    "back_50ms": lambda ts: ts - 50_000_000 if ts >= _at(3.0) else ts,
}


@pytest.mark.parametrize("case", sorted(_SLIDE_STALLS))
def test_a_short_stall_in_a_slide_keeps_one_slip(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    """Header dt <= 0 inside a short stall falls back to log-time dt: no split slip."""
    fixture = synth.build_papillarray_ros2(tmp_path / "short.mcap", stamp=_SLIDE_STALLS[case])
    reference = synth.build_papillarray_ros2(tmp_path / "normal.mcap")
    with caplog.at_level("WARNING"):
        result = _analyze_papillarray(fixture, tmp_path / "c")
    normal = _analyze_papillarray(reference, tmp_path / "n")
    assert "header stamps" not in caplog.text
    assert result.clock == "header"
    _check_events(result.events.to_pylist(), "PTS-0042", synth.PAPILLARRAY_PHASE)

    def rated(analysis: object) -> int:
        return sum(f["shear_rate"] is not None for f in analysis.frames.to_pylist())

    assert rated(result) == rated(normal)  # no shear rate dropped by the stall


def test_wrong_message_type_and_unknown_override_fail_before_reading() -> None:
    sensors = [{"topic": "/robot/status", "sensor_model": "xela_uskin", "sensor_id": "x"}]
    with pytest.raises(ValueError, match="SensStream"):
        _run(synth.XELA_FIXTURE, sensors)
    with pytest.raises(ValueError, match="unknown sensor_id"):
        _run(synth.XELA_FIXTURE, XELA_SENSORS, overrides={"XELA-R-1": {"contact": {"m_on": 3}}})
    # An id the {sensor_pos} template can produce passes the early check.
    _run(synth.XELA_FIXTURE, XELA_SENSORS, overrides={"XELA-L-2": {"contact": {"m_on": 3}}})


def test_export_is_the_calibration_used_even_if_the_store_changes_meanwhile(
    tmp_path: pathlib.Path,
) -> None:
    """Another run replacing a stored taxel baseline mid-run must not leak into this export."""
    import numpy as np

    from bagel_mcp.pipeline.tasks.reduce.tactile_taxels import ReduceTactileTaxels
    from bagel_mcp.tactile.calibration import calibration_store, copy_beside

    task = ReduceTactileTaxels(sensors=XELA_SENSORS)
    task.setup(path=str(synth.XELA_FIXTURE))
    _log, _topics, result = task.analyze()
    assert set(result.calibrations) == {"XELA-L-1", "XELA-L-2"}
    used = {sid: cal.reference.copy() for sid, cal in result.calibrations.items()}
    # A concurrent run recalibrates the same units between analysis and export.
    store = calibration_store()
    for cal in result.calibrations.values():
        replacement = store.load(cal.sensor_id)
        replacement.reference = replacement.reference + 50.0
        replacement.created_at_ns += 1
        store.save(replacement)
    base = tmp_path / "run"
    written, table = copy_beside(store, base, result.calibration, result.calibrations)
    rows = {r["sensor_id"]: r for r in table.to_pylist()}
    for sid, reference in used.items():
        exported = np.load(base.parent / rows[sid]["reference_array_path"])
        np.testing.assert_array_equal(exported, reference)
        assert rows[sid]["reference_frame_path"] is None  # taxel: no image
    assert all(p.exists() for p in written) and len(written) == 4  # 2 arrays x 2 units


def test_one_store_lookup_decides_reuse(tmp_path: pathlib.Path) -> None:
    """A load that misses mid-save (the store's rename gap) must not crash the analysis.

    The stored baseline is found once; any later lookup for the same unit returns
    None, as a concurrent save's directory swap could. With two lookups the second
    miss used to send the unit to "calibrate" with an empty frame buffer.
    """
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig
    from bagel_mcp.tactile.logs import McapLog
    from bagel_mcp.tactile.taxel_analyze import analyze_taxels, resolve_taxel_topics

    log = McapLog([synth.XELA_FIXTURE])
    topics = resolve_taxel_topics(
        sorted(log.topic_types()), [SensorMapping.model_validate(s) for s in XELA_SENSORS]
    )
    first = analyze_taxels(log, topics, TactileConfig.load(), CalibrationStore(tmp_path))

    seen: set[str] = set()

    class GappyStore(CalibrationStore):
        def load(self, sensor_id: str):  # noqa: ANN202 -- test double
            if sensor_id in seen:
                return None  # the gap between final.rename(retired) and staging.rename(final)
            seen.add(sensor_id)
            return super().load(sensor_id)

    again = analyze_taxels(log, topics, TactileConfig.load(), GappyStore(tmp_path))
    assert again.calibration.equals(first.calibration)  # reused, not recomputed
    assert again.events.equals(first.events)


def test_per_unit_signal_override_changes_what_is_read() -> None:
    """overrides: {unit: {source: {signal: ...}}} must change the values, not just the label."""
    unit = PAPILLARRAY_SENSORS[0]["sensor_id"]
    out = _run(
        synth.PAPILLARRAY_ROS2_FIXTURE,
        PAPILLARRAY_SENSORS,
        overrides={unit: {"source": {"signal": "displacement"}}},
    )
    frames = pq.read_table(out["tactile_taxel_frames"], partitioning=None).to_pylist()
    hold = next(f for f in frames if f["timestamp_ns"] >= _at(2.5))
    # Displacement (mm) = compliance x force (N): half the force reading at the centre.
    expected = synth.PAPILLARRAY_PRESS * synth.PAPILLARRAY_COMPLIANCE
    assert hold["normal_force_max"] == pytest.approx(expected, abs=0.05)
    (calibration,) = pq.read_table(out["tactile_calibration"], partitioning=None).to_pylist()
    assert calibration["sensor_id"] == unit


def test_per_unit_signal_override_on_one_xela_sensor_and_format_override_refused() -> None:
    # One sensor on the bus asks for the server's forces, which this fixture leaves empty:
    # the error proves that sensor (and only it) is read with its own signal.
    with pytest.raises(Exception, match="sensor_pos 2 has no 'forces'"):
        _run(
            synth.XELA_FIXTURE,
            XELA_SENSORS,
            overrides={"XELA-L-2": {"source": {"signal": "forces"}}},
        )
    with pytest.raises(Exception, match="source.format"):
        _run(
            synth.XELA_FIXTURE,
            XELA_SENSORS,
            overrides={
                "XELA-L-1": {"source": {"format": "papillarray_sensorstate", "signal": "force"}}
            },
        )


def test_a_calibration_from_a_newer_release_is_reused_not_recomputed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """2.5.18 and a later release sharing a store must not recompute back and forth."""
    import json

    from bagel_mcp.settings import settings

    first = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)
    created = pq.read_table(first["tactile_calibration"], partitioning=None).to_pylist()[0]
    root = pathlib.Path(settings.ARTIFACT_DIRECTORY) / "tactile_calibration"
    (meta_path,) = root.glob("PTS-0042-*/calibration.json")
    meta = json.loads(meta_path.read_text())
    meta["settings"]["window_rule"] = "a_rule_from_a_later_release"
    meta_path.write_text(json.dumps(meta))
    with caplog.at_level("WARNING"):
        second = _run(synth.PAPILLARRAY_ROS2_FIXTURE, PAPILLARRAY_SENSORS)
    assert "recalibrating" not in caplog.text
    reused = pq.read_table(second["tactile_calibration"], partitioning=None).to_pylist()[0]
    assert reused["created_at_ns"] == created["created_at_ns"]
    assert json.loads(meta_path.read_text())["settings"]["window_rule"] == (
        "a_rule_from_a_later_release"
    )
