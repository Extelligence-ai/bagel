"""End to end on the committed SYNTHETIC fixture: MCAP in, reduced MCAP + Parquet out.

Runs inside the ros2-jazzy-tactile image in CI (and on the host with the `tactile`
extra). The fixture is rendered, not recorded; see test/tactile/synthetic.py.
"""

import pathlib

import numpy as np
import pyarrow.parquet as pq
import pytest
from mcap.reader import make_reader

pytest.importorskip("cv2")

from bagel_mcp.pipeline import base
from bagel_mcp.tactile import schema
from test.tactile import synthetic

FIXTURE = synthetic.FIXTURE
SENSORS = [
    {"topic": "/digit/image_raw", "sensor_model": "digit", "sensor_id": "DIGIT-D20001"},
    {
        "topic_regex": r"/gelsight/image/(?P<kind>compressed)",
        "sensor_model": "gelsight_mini",
        "sensor_id": "GS-MINI-2412",
        "finger_id": "right",
    },
]
SECOND = 1_000_000_000


def _run(**args: object) -> list[pathlib.Path]:
    config = {
        "name": "tactile_reduce",
        "site": "lab",
        "asset": "gripper",
        "path": str(FIXTURE),
        "allow_failure": False,
        "cadence": {"topic": "/robot/status", "when": "once_at_end"},
        "tasks": [
            {
                "module": "bagel_mcp.pipeline.tasks.reduce.tactile",
                "args": {"sensors": SENSORS, **args},
            }
        ],
    }
    return base.Pipeline.build(config).run_all()


def _messages(path: pathlib.Path) -> list[tuple[str, str, str, int]]:
    with open(path, "rb") as stream:
        return [
            (channel.topic, schema.name, channel.message_encoding, message.log_time)
            for schema, channel, message in make_reader(stream).iter_messages(log_time_order=True)
        ]


def _phase_ns(seconds: float) -> int:
    return synthetic.START_NS + round(seconds * SECOND)


def test_fixture_is_committed() -> None:
    assert FIXTURE.exists(), "run: uv run python -m test.tactile.synthetic"


def test_reduce_keeps_events_drops_idle_and_preserves_message_types() -> None:
    produced = _run()
    mcap_out = next(p for p in produced if p.suffix == ".mcap")
    tables = {
        p.name.split(".")[-2]: pq.read_table(p, partitioning=None)
        for p in produced
        if p.suffix == ".parquet"
    }
    assert set(tables) == {"tactile_frames", "tactile_events", "tactile_calibration"}
    assert tables["tactile_frames"].schema.equals(schema.TACTILE_FRAMES)
    assert tables["tactile_events"].schema.equals(schema.TACTILE_EVENTS)
    assert tables["tactile_calibration"].schema.equals(schema.TACTILE_CALIBRATION)

    source = _messages(FIXTURE)
    reduced = _messages(mcap_out)
    # Same topics, schemas and encodings; reduced is a subset of the source records.
    assert {m[:3] for m in reduced} == {m[:3] for m in source}
    assert set(reduced) <= set(source)
    # The non-tactile topic passes through whole.
    assert [m for m in reduced if m[0] == "/robot/status"] == [
        m for m in source if m[0] == "/robot/status"
    ]
    tactile_in = [m for m in source if m[0] != "/robot/status"]
    tactile_out = [m for m in reduced if m[0] != "/robot/status"]
    assert 0 < len(tactile_out) < len(tactile_in)

    frames = tables["tactile_frames"].to_pylist()
    assert {f["sensor_model"] for f in frames} == {"digit", "gelsight_mini"}
    # Header stamps (ROS 2 sec/nanosec) arrive as timestamp_ns, frame indices in order.
    digit = [f for f in frames if f["sensor_id"] == "DIGIT-D20001"]
    assert digit[0]["timestamp_ns"] == synthetic.START_NS
    assert digit[1]["timestamp_ns"] - digit[0]["timestamp_ns"] == round(SECOND / 30)
    assert [f["frame_index"] for f in digit] == list(range(len(digit)))
    assert (digit[0]["width"], digit[0]["height"], digit[0]["encoding"]) == (48, 36, "rgb8")
    gel = [f for f in frames if f["sensor_id"] == "GS-MINI-2412"]
    assert (gel[0]["width"], gel[0]["height"], gel[0]["encoding"]) == (64, 48, "jpeg")
    assert gel[0]["finger_id"] == "right"

    events = tables["tactile_events"].to_pylist()
    for sensor_id, phase in (
        ("DIGIT-D20001", synthetic.DIGIT_PHASE),
        ("GS-MINI-2412", synthetic.GELSIGHT_PHASE),
    ):
        mine = [e for e in events if e["sensor_id"] == sensor_id]
        assert [e["event_type"] for e in mine] == ["contact", "slip", "release"], sensor_id
        contact, slip, release = mine
        assert _phase_ns(phase.press) <= contact["t_start_ns"] <= _phase_ns(phase.hold)
        assert _phase_ns(phase.release) <= contact["t_end_ns"] <= _phase_ns(phase.lifted + 0.2)
        assert _phase_ns(phase.slide) <= slip["t_start_ns"] <= _phase_ns(phase.slide + 0.2)
        assert (
            _phase_ns(phase.slide_end - 0.2) <= slip["t_end_ns"] <= _phase_ns(phase.slide_end + 0.1)
        )
        assert (
            contact["t_start_ns"] <= slip["t_start_ns"] <= slip["t_end_ns"] <= contact["t_end_ns"]
        )
        assert release["n_frames"] == 0 and release["t_end_ns"] > contact["t_end_ns"]
        assert all(e["sensor_kind"] == "vision" for e in mine)

    # Every kept tactile frame lies within an event's padded window (any sensor: union).
    pad = round(0.2 * SECOND)
    spans = [
        (e["t_start_ns"] - pad, e["t_end_ns"] + pad) for e in events if e["event_type"] != "release"
    ]
    kept = {(f["source_topic"], f["frame_index"]) for f in frames if f["event_id"] is not None}
    assert kept, "event_id must be set on frames inside events"
    for message in tactile_out:
        assert any(lo - SECOND // 25 <= message[3] <= hi + SECOND // 25 for lo, hi in spans)


def test_calibration_is_stored_per_sensor_and_reused(caplog: pytest.LogCaptureFixture) -> None:
    first = _run()
    cal_first = pq.read_table(
        next(p for p in first if "calibration" in p.name), partitioning=None
    ).to_pylist()
    caplog.clear()
    with caplog.at_level("INFO"):
        second = _run()
    cal_second = pq.read_table(
        next(p for p in second if "calibration" in p.name), partitioning=None
    ).to_pylist()
    assert {c["sensor_id"] for c in cal_first} == {"DIGIT-D20001", "GS-MINI-2412"}
    assert cal_first == cal_second  # same created_at_ns: loaded, not recomputed
    assert "Reusing stored tactile calibration for DIGIT-D20001" in caplog.text
    output_dir = next(p for p in first if p.suffix == ".mcap").parent
    for row in cal_first:
        for column in ("reference_frame_path", "reference_array_path", "noise_sigma_path"):
            assert "/" not in row[column], "paths are relative to the output"
            assert (output_dir / row[column]).exists()

    third = _run(recalibrate=True)
    cal_third = pq.read_table(
        next(p for p in third if "calibration" in p.name), partitioning=None
    ).to_pylist()
    assert all(
        c3["created_at_ns"] > c1["created_at_ns"]
        for c1, c3 in zip(cal_first, cal_third, strict=True)
    )


def test_drop_other_topics_and_padding_args() -> None:
    produced = _run(drop_other_topics=True, pre_seconds=0.0, post_seconds=0.0)
    mcap_out = next(p for p in produced if p.suffix == ".mcap")
    unpadded = _messages(mcap_out)  # read now: the next run reuses the artifact path
    assert {m[0] for m in unpadded} == {"/digit/image_raw", "/gelsight/image/compressed"}
    padded = _run(drop_other_topics=True, pre_seconds=0.5, post_seconds=0.5)
    assert len(_messages(next(p for p in padded if p.suffix == ".mcap"))) > len(unpadded)


def test_unmapped_log_is_refused() -> None:
    config_sensors = [{"topic": "/nope", "sensor_model": "digit", "sensor_id": "x"}]
    with pytest.raises(ValueError, match="match no image topic"):
        _run_with(config_sensors)


def _run_with(sensors: list[dict]) -> None:
    config = {
        "name": "tactile_reduce",
        "site": "lab",
        "asset": "gripper",
        "path": str(FIXTURE),
        "allow_failure": False,
        "cadence": {"topic": "/robot/status", "when": "once_at_end"},
        "tasks": [
            {"module": "bagel_mcp.pipeline.tasks.reduce.tactile", "args": {"sensors": sensors}}
        ],
    }
    base.Pipeline.build(config).run_all()


def test_detection_is_repeatable(tmp_path: pathlib.Path) -> None:
    from bagel_mcp.tactile.analyze import analyze
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics
    from bagel_mcp.tactile.logs import McapLog

    files = [FIXTURE]
    sensors = resolve_topics(
        sorted(McapLog(files).image_topics()), [SensorMapping.model_validate(s) for s in SENSORS]
    )
    runs = [
        analyze(McapLog(files), sensors, TactileConfig.load(), CalibrationStore(tmp_path / str(i)))
        for i in range(2)
    ]
    assert runs[0].frames.equals(runs[1].frames)
    assert runs[0].events.equals(runs[1].events)


def test_mcap_directory_with_colliding_channel_ids(tmp_path: pathlib.Path) -> None:
    from bagel_mcp.pipeline import mcap_raw

    directory = tmp_path / "split_log"
    directory.mkdir()
    records = list(mcap_raw.iter_raw_messages([FIXTURE]))
    # Each file numbers its channels from 1, so ids collide across the two files.
    mcap_raw.write_raw_messages(
        directory / "a.mcap", (r for r in records if r[1].topic != "/digit/image_raw")
    )
    mcap_raw.write_raw_messages(
        directory / "b.mcap", (r for r in records if r[1].topic == "/digit/image_raw")
    )
    config = {
        "name": "tactile_reduce",
        "site": "lab",
        "asset": "gripper",
        "path": str(directory),
        "allow_failure": False,
        "cadence": {"topic": "/robot/status", "when": "once_at_end"},
        "tasks": [
            {"module": "bagel_mcp.pipeline.tasks.reduce.tactile", "args": {"sensors": SENSORS}}
        ],
    }
    produced = base.Pipeline.build(config).run_all()
    reduced = _messages(next(p for p in produced if p.suffix == ".mcap"))
    source = _messages(FIXTURE)
    assert {m[:3] for m in reduced} == {m[:3] for m in source}  # topic <-> schema intact
    assert set(reduced) <= set(source)
    assert any(m[0] == "/digit/image_raw" for m in reduced)


def _tables(produced: list[pathlib.Path]) -> dict[str, list[dict]]:
    return {
        p.name.split(".")[-2]: pq.read_table(p, partitioning=None).to_pylist()
        for p in produced
        if p.suffix == ".parquet"
    }


def test_split_files_are_read_in_time_order_not_name_order(tmp_path: pathlib.Path) -> None:
    """``recording_10.mcap`` sorts before ``recording_2.mcap`` as a string."""
    from bagel_mcp.pipeline import mcap_raw
    from bagel_mcp.tactile.logs import McapLog

    directory = tmp_path / "split_log"
    directory.mkdir()
    records = list(mcap_raw.iter_raw_messages([FIXTURE]))
    cut = _phase_ns(3.0)  # inside the DIGIT contact, so an event spans the split
    early, late = directory / "recording_2.mcap", directory / "recording_10.mcap"
    mcap_raw.write_raw_messages(early, (r for r in records if r[2].log_time < cut))
    mcap_raw.write_raw_messages(late, (r for r in records if r[2].log_time >= cut))
    assert McapLog([late, early]).mcap_files == [early, late]

    whole = _run()
    split = _run_split(directory)
    whole_tables, split_tables = _tables(whole), _tables(split)
    keys = ("sensor_id", "event_type", "t_start_ns", "t_end_ns", "n_frames")
    assert [{k: e[k] for k in keys} for e in split_tables["tactile_events"]] == [
        {k: e[k] for k in keys} for e in whole_tables["tactile_events"]
    ]
    assert len(split_tables["tactile_frames"]) == len(whole_tables["tactile_frames"])
    reduced = _messages(next(p for p in split if p.suffix == ".mcap"))
    assert reduced == _messages(next(p for p in whole if p.suffix == ".mcap"))


def test_split_order_falls_back_to_natural_name_order(tmp_path: pathlib.Path) -> None:
    """Files that start at the same time (or hold no messages) keep natural name order."""
    from bagel_mcp.pipeline import mcap_raw
    from bagel_mcp.tactile.logs import chronological

    records = list(mcap_raw.iter_raw_messages([FIXTURE]))[:1]
    names = ["part_10.mcap", "part_2.mcap", "part_1.mcap"]
    for name in names:
        mcap_raw.write_raw_messages(tmp_path / name, iter(records))
    mcap_raw.write_raw_messages(tmp_path / "empty_0.mcap", iter([]))
    ordered = chronological([tmp_path / n for n in [*names, "empty_0.mcap"]])
    assert [p.name for p in ordered] == [
        "part_1.mcap",
        "part_2.mcap",
        "part_10.mcap",
        "empty_0.mcap",
    ]


def _run_split(directory: pathlib.Path) -> list[pathlib.Path]:
    config = {
        "name": "tactile_reduce",
        "site": "lab",
        "asset": "gripper",
        "path": str(directory),
        "allow_failure": False,
        "cadence": {"topic": "/robot/status", "when": "once_at_end"},
        "tasks": [
            {"module": "bagel_mcp.pipeline.tasks.reduce.tactile", "args": {"sensors": SENSORS}}
        ],
    }
    return base.Pipeline.build(config).run_all()


def _analyze_fixture(  # noqa: ANN202
    fixture: pathlib.Path, store_dir: pathlib.Path, model_overrides: dict | None = None
):
    from bagel_mcp.tactile.analyze import analyze
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics
    from bagel_mcp.tactile.logs import McapLog

    log = McapLog([fixture])
    sensors = resolve_topics(
        sorted(log.image_topics()), [SensorMapping.model_validate(s) for s in SENSORS]
    )
    config = TactileConfig.load(model_overrides=model_overrides)
    return analyze(log, sensors, config, CalibrationStore(store_dir))


def test_stalled_header_stamps_keep_only_the_touch(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The DIGIT's header stamp never moves while log time advances: one touch, one slip."""
    fixture = synthetic.build(tmp_path / "stalled.mcap", digit_stamp=lambda _: synthetic.START_NS)
    with caplog.at_level("WARNING"):
        result = _analyze_fixture(fixture, tmp_path / "c")
    assert "DIGIT-D20001: header stamps stood still" in caplog.text
    assert "GS-MINI-2412" not in caplog.text
    assert result.clock == "log_time"
    events = result.events.to_pylist()
    assert {e["clock"] for e in events} == {"log_time"}
    assert {r["clock"] for r in result.calibration.to_pylist()} == {"log_time"}
    for sensor_id, phase in (
        ("DIGIT-D20001", synthetic.DIGIT_PHASE),
        ("GS-MINI-2412", synthetic.GELSIGHT_PHASE),
    ):
        mine = [e for e in events if e["sensor_id"] == sensor_id]
        assert [e["event_type"] for e in mine] == ["contact", "slip", "release"], sensor_id
        contact, slip, _ = mine
        assert _phase_ns(phase.press) <= contact["t_start_ns"] <= _phase_ns(phase.hold)
        assert _phase_ns(phase.release) <= contact["t_end_ns"] <= _phase_ns(phase.lifted + 0.2)
        assert _phase_ns(phase.slide) <= slip["t_start_ns"] <= _phase_ns(phase.slide + 0.2)

    digit = [f for f in result.frames.to_pylist() if f["sensor_id"] == "DIGIT-D20001"]
    assert {f["timestamp_ns"] for f in digit} == {synthetic.START_NS}  # as recorded
    kept = sorted(result.log_times[k] for k in result.kept_frames if k[0] == "/digit/image_raw")
    # Both touches are kept (windows are united), the idle start and end are not.
    first, last = synthetic.DIGIT_PHASE.press, synthetic.GELSIGHT_PHASE.lifted
    assert _phase_ns(first - 0.25) <= kept[0] and kept[-1] <= _phase_ns(last + 0.45)
    tagged = [f for f in digit if f["event_id"] is not None]
    assert 0 < len(tagged) < len(digit) * 0.6


@pytest.mark.parametrize("mode", ["static", "time_local"])
def test_a_stalled_run_on_log_time_matches_the_same_run_with_good_stamps(
    tmp_path: pathlib.Path, mode: str
) -> None:
    """The stalled fixture's log times are the normal fixture's stamps: same results.

    ``time_local`` (the gelsight_markers baseline) measures its quiet and onset windows
    in time, so it must run on log time too.
    """
    overrides = {m: {"baseline": {"mode": mode}} for m in ("digit", "gelsight_mini")}
    fixture = synthetic.build(tmp_path / "stalled.mcap", digit_stamp=lambda _: synthetic.START_NS)
    stalled = _analyze_fixture(fixture, tmp_path / "s", overrides)
    # Built here, like the stalled copy (see the taxel test of a repeated stamp).
    reference = synthetic.build(tmp_path / "normal.mcap")
    normal = _analyze_fixture(reference, tmp_path / "n", overrides)
    assert (stalled.clock, normal.clock) == ("log_time", "header")
    assert stalled.events.drop(["clock"]).equals(normal.events.drop(["clock"]))
    assert stalled.kept_frames == normal.kept_frames
    columns = [c for c in normal.frames.column_names if c != "timestamp_ns"]
    assert stalled.frames.select(columns).equals(normal.frames.select(columns))


def test_one_repeated_stamp_keeps_header_time(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A single duplicate stamp is below the stall tolerance: nothing changes."""
    dup = _phase_ns(1.0)
    gap = round(SECOND / 30)
    fixture = synthetic.build(
        tmp_path / "dup.mcap", digit_stamp=lambda ts: ts - gap if dup <= ts < dup + gap else ts
    )
    with caplog.at_level("WARNING"):
        result = _analyze_fixture(fixture, tmp_path / "c")
    reference = synthetic.build(tmp_path / "normal.mcap")  # same CPU math as the copy
    normal = _analyze_fixture(reference, tmp_path / "n")
    assert "header stamps" not in caplog.text
    assert result.clock == "header"
    assert result.events.equals(normal.events)
    assert result.kept_frames == normal.kept_frames


def test_reusing_a_calibration_with_changed_preprocessing_is_refused() -> None:
    _run()
    with pytest.raises(ValueError, match="recalibrate"):
        _run(model_overrides={"digit": {"preprocess": {"blur_ksize": 3}}})
    _run(model_overrides={"digit": {"preprocess": {"blur_ksize": 3}}}, recalibrate=True)


def test_calibration_search_stops_at_its_time_limit(tmp_path: pathlib.Path) -> None:
    from bagel_mcp.tactile.analyze import analyze
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics
    from bagel_mcp.tactile.logs import McapLog

    files = [FIXTURE]
    sensors = resolve_topics(
        sorted(McapLog(files).image_topics()), [SensorMapping.model_validate(s) for s in SENSORS]
    )
    # 0.5 s at 30 fps is 15 frames, fewer than n_reference_frames=30: the window
    # must stop at 0.5 s instead of waiting for 30 frames.
    config = TactileConfig.load(model_overrides={"digit": {"calibration": {"search_seconds": 0.5}}})
    result = analyze(McapLog(files), sensors, config, CalibrationStore(tmp_path))
    rows = {r["sensor_id"]: r for r in result.calibration.to_pylist()}
    assert rows["DIGIT-D20001"]["n_reference_frames"] == 16  # frames 0..15 span 0.5 s


def test_a_mapping_that_matches_no_topic_fails_loudly() -> None:
    typo = [
        SENSORS[0],
        {"topic": "/gelsight/image/compresed", "sensor_model": "gelsight_mini", "sensor_id": "G"},
    ]
    with pytest.raises(ValueError, match="match no image topic"):
        _run_with(typo)


def test_an_override_for_an_unknown_sensor_fails_loudly() -> None:
    with pytest.raises(ValueError, match="unknown sensor_id"):
        _run(overrides={"DIGIT-D2OOO1": {"contact": {"k_sigma": 5.0}}})


def test_reuse_is_refused_when_calibration_method_changes() -> None:
    _run()
    with pytest.raises(ValueError, match="method"):
        _run(model_overrides={"digit": {"calibration": {"method": "median_first_n"}}})


def test_export_is_the_calibration_used_even_if_the_store_changes_meanwhile(
    tmp_path: pathlib.Path,
) -> None:
    """Another run replacing the stored calibration mid-run must not leak into this export."""
    import numpy as np

    from bagel_mcp.pipeline.tasks.reduce.tactile import (
        ReduceTactile,
        calibration_store,
    )

    task = ReduceTactile(sensors=SENSORS)
    task.setup(path=str(FIXTURE))
    _log, _sensors, result = task.analyze()
    used = {sid: cal.reference.copy() for sid, cal in result.calibrations.items()}
    # A concurrent run recalibrates the same units between analysis and export.
    store = calibration_store()
    for cal in result.calibrations.values():
        replacement = store.load(cal.sensor_id)
        replacement.reference = replacement.reference + 50.0
        replacement.created_at_ns += 1
        store.save(replacement)
    base = tmp_path / "run"
    written = ReduceTactile._calibration_copies(base, result)
    rows = {r["sensor_id"]: r for r in result.calibration.to_pylist()}
    for sid, reference in used.items():
        exported = np.load(base.parent / rows[sid]["reference_array_path"])
        np.testing.assert_array_equal(exported, reference)
        assert (base.parent / rows[sid]["reference_frame_path"]).exists()
    assert all(p.exists() for p in written)


def test_analysis_looks_each_stored_calibration_up_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bagel_mcp.tactile.analyze import analyze
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics
    from bagel_mcp.tactile.logs import McapLog

    log = McapLog([FIXTURE])
    sensors = resolve_topics(
        sorted(log.image_topics()), [SensorMapping.model_validate(s) for s in SENSORS]
    )
    store = CalibrationStore(tmp_path)
    analyze(log, sensors, TactileConfig.load(), store)  # creates the calibrations
    calls: list[str] = []
    original = CalibrationStore.load
    monkeypatch.setattr(
        CalibrationStore, "load", lambda self, sid: calls.append(sid) or original(self, sid)
    )
    analyze(log, sensors, TactileConfig.load(), store)
    assert sorted(calls) == sorted(s.sensor_id for s in sensors.values())


# A DIGIT run whose stillest window is a held press: idle (0-1.0 s), a press held
# still (1.3-4.5 s, a little quieter than idle: the stillest window by a hair), a release and
# idle again. The stillest-window rule of 2.5.17 baselined on the hold, which inverts
# contact: the hold reads as idle and both idle stretches as contact.
HELD_PRESS = synthetic.Phase(press=1.0, hold=1.3, slide=9.0, slide_end=9.5, release=4.5, lifted=4.8)


def _held_press_fixture(path: pathlib.Path) -> pathlib.Path:
    from mcap_ros2.writer import Writer

    from bagel_mcp.tactile import images

    rng = np.random.default_rng(20261209)
    y, x = np.mgrid[0:36, 0:48]
    disc = ((x - 24) ** 2 + (y - 18) ** 2) < 100
    with open(path, "wb") as stream:
        writer = Writer(stream)
        image = writer.register_msgdef("sensor_msgs/msg/Image", images.ROS2_IMAGE_MSGDEF)
        status = writer.register_msgdef("std_msgs/msg/String", "string data\n")
        for i in range(int(6.0 * 30)):
            t = i / 30
            ts = _phase_ns(t)
            depth = synthetic._depth(t, HELD_PRESS)
            noise = 1.35 if depth == 1.0 else 1.5
            gray = 120.0 + rng.normal(0.0, noise, (36, 48)) - 50.0 * depth * disc
            rgb = np.repeat(np.clip(np.rint(gray), 0, 255).astype(np.uint8)[..., None], 3, axis=2)
            writer.write_message(
                "/digit/image_raw", image, images.ros2_image(ts, "digit", rgb), log_time=ts,
                publish_time=ts,
            )  # fmt: skip
            if i % 3 == 0:
                writer.write_message("/robot/status", status, {"data": "tick"}, log_time=ts + 1)
        writer.finish()
    return path


def test_a_held_press_that_is_the_stillest_window_is_not_the_reference(
    tmp_path: pathlib.Path,
) -> None:
    from bagel_mcp.tactile import calibration
    from bagel_mcp.tactile.analyze import analyze
    from bagel_mcp.tactile.calibration import CalibrationStore
    from bagel_mcp.tactile.config import SensorMapping, TactileConfig, resolve_topics
    from bagel_mcp.tactile.logs import McapLog
    from bagel_mcp.tactile.vision import preprocess

    fixture = _held_press_fixture(tmp_path / "held.mcap")
    log = McapLog([fixture])
    sensors = resolve_topics(sorted(log.image_topics()), [SensorMapping.model_validate(SENSORS[0])])
    config = TactileConfig.load()
    # The fixture is what it claims: the stillest window is inside the hold.
    digit = config.for_unit("digit", "DIGIT-D20001")
    stack = np.stack([preprocess(f.gray, digit) for f in log.iter_frames(["/digit/image_raw"])])
    assert calibration.lowest_variance_window(stack[:150], 30) >= 39  # 1.3 s at 30 fps

    result = analyze(log, sensors, config, CalibrationStore(tmp_path / "store"))
    assert result.calibrations["DIGIT-D20001"].window_start_index == 0  # the idle start
    contacts = [e for e in result.events.to_pylist() if e["event_type"] == "contact"]
    assert len(contacts) == 1
    assert _phase_ns(HELD_PRESS.press) <= contacts[0]["t_start_ns"] <= _phase_ns(HELD_PRESS.hold)
    assert _phase_ns(HELD_PRESS.release) <= contacts[0]["t_end_ns"] <= _phase_ns(5.0)


def _stored_digit_meta() -> pathlib.Path:
    from bagel_mcp.settings import settings

    root = pathlib.Path(settings.ARTIFACT_DIRECTORY) / "tactile_calibration"
    (meta_path,) = root.glob("DIGIT-D20001-*/calibration.json")
    return meta_path


def _calibration_rows(produced: list[pathlib.Path]) -> dict[str, dict]:
    table = pq.read_table(next(p for p in produced if "calibration" in p.name), partitioning=None)
    return {r["sensor_id"]: r for r in table.to_pylist()}


@pytest.mark.parametrize(
    "old_rule",
    [
        None,  # 2.5.17: no window_rule, the stillest window
        # pre-release 2.5.18 builds, including the run-5 benchmark store
        "stillest_unless_it_differs_from_earliest_within_0.5_k4_on0.01",
    ],
)
def test_a_camera_calibration_stored_by_an_older_window_rule_is_recomputed_once(
    caplog: pytest.LogCaptureFixture, old_rule: str | None
) -> None:
    """An older rule could take the stillest window, a held press: recompute it."""
    import json

    from bagel_mcp.tactile.calibration import VISION_WINDOW_RULE

    created = _calibration_rows(_run())
    meta_path = _stored_digit_meta()
    meta = json.loads(meta_path.read_text())
    window = meta["window_start_index"]
    assert meta["settings"]["window_rule"] == VISION_WINDOW_RULE
    if old_rule is None:
        del meta["settings"]["window_rule"]  # as 2.5.17 stored it
    else:
        meta["settings"]["window_rule"] = old_rule
    meta_path.write_text(json.dumps(meta))

    with caplog.at_level("WARNING"):
        redone = _calibration_rows(_run())
    shown = old_rule or "stillest"
    assert f"DIGIT-D20001 was made by an older window rule ({shown}" in caplog.text
    assert "recalibrating it" in caplog.text
    assert redone["DIGIT-D20001"]["created_at_ns"] > created["DIGIT-D20001"]["created_at_ns"]
    # The GelSight calibration had the rule: reused, not recomputed.
    assert redone["GS-MINI-2412"]["created_at_ns"] == created["GS-MINI-2412"]["created_at_ns"]
    # Recomputed by the new rule (the earliest still window), with a record of the old one.
    meta = json.loads(meta_path.read_text())
    assert meta["window_start_index"] <= window
    kept = meta["settings"]["recomputed_from"]
    assert kept["window_rule"] == old_rule
    assert kept["created_at_ns"] == created["DIGIT-D20001"]["created_at_ns"]
    assert f"The old one is kept at {kept['kept_at']}" in caplog.text
    assert json.loads(meta_path.read_text())["settings"]["window_rule"] == VISION_WINDOW_RULE
    caplog.clear()
    with caplog.at_level("WARNING"):
        reused = _calibration_rows(_run())
    assert "recalibrating" not in caplog.text
    assert reused["DIGIT-D20001"]["created_at_ns"] == redone["DIGIT-D20001"]["created_at_ns"]


def test_a_retired_calibration_restored_with_the_current_rule_is_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The runbook's restore: copy the retired copy back and set the current rule."""
    import json
    import shutil

    from bagel_mcp.tactile.calibration import VISION_WINDOW_RULE

    created = _calibration_rows(_run())
    meta_path = _stored_digit_meta()
    meta = json.loads(meta_path.read_text())
    del meta["settings"]["window_rule"]  # a 2.5.17 calibration
    meta_path.write_text(json.dumps(meta))
    _run()  # recomputed; the old one goes to retired/
    kept_at = pathlib.Path(
        json.loads(meta_path.read_text())["settings"]["recomputed_from"]["kept_at"]
    )

    unit_dir = meta_path.parent
    shutil.rmtree(unit_dir)
    shutil.copytree(kept_at, unit_dir)
    restored = json.loads(meta_path.read_text())
    restored["settings"]["window_rule"] = VISION_WINDOW_RULE
    meta_path.write_text(json.dumps(restored))
    caplog.clear()
    with caplog.at_level("WARNING"):
        reused = _calibration_rows(_run())
    assert "recalibrating" not in caplog.text
    assert reused["DIGIT-D20001"]["created_at_ns"] == created["DIGIT-D20001"]["created_at_ns"]


def test_a_camera_median_first_n_calibration_from_2_5_17_is_reused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``median_first_n`` has no window rule: its 2.5.17 settings still match."""
    import json

    first_n = {"digit": {"calibration": {"method": "median_first_n"}}}
    created = _calibration_rows(_run(model_overrides=first_n))
    meta_path = _stored_digit_meta()
    meta = json.loads(meta_path.read_text())
    assert "window_rule" not in meta["settings"]
    with caplog.at_level("WARNING"):
        reused = _calibration_rows(_run(model_overrides=first_n))
    assert "recalibrating" not in caplog.text
    assert reused["DIGIT-D20001"]["created_at_ns"] == created["DIGIT-D20001"]["created_at_ns"]


def test_tuning_contact_thresholds_keeps_the_stored_calibration() -> None:
    """The window rule reads no ``contact`` threshold, so a tuned unit reuses its reference."""
    created = _calibration_rows(_run())
    tuned = {"DIGIT-D20001": {"contact": {"on_thresh": 0.02, "off_thresh": 0.01, "k_sigma": 5.0}}}
    reused = _calibration_rows(_run(overrides=tuned))
    assert reused["DIGIT-D20001"]["created_at_ns"] == created["DIGIT-D20001"]["created_at_ns"]
