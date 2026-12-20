"""Navigation scores on synthetic recordings with exact ground truth."""

import bz2
import dataclasses
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import lz4.frame
import pydantic
import pytest
import zstandard
from mcap.reader import make_reader
from mcap.summary import Summary
from mcap.writer import IndexType, Writer

from bagel_mcp import bags
from bagel_mcp.bags.base import TopicInfo
from bagel_mcp.nav import frames, read
from bagel_mcp.nav.read import ROLES, RecordingError, RecordingTooLargeError
from bagel_mcp.nav.scores import (
    Frames,
    NavConfig,
    Plans,
    Source,
    Window,
    _goal_of,
    _inferred_arrival,
    _travel,
    goal_windows,
    published_goal,
    recovery,
    recovery_intervals,
    score,
)
from bagel_mcp.settings import settings
from scripts import build_nav_fixtures as fixtures

CONFIG = NavConfig(robot_radius=0.2)
QUIET = ("/cmd_vel", "/cmd_vel_smoothed")
# Sampling is 10 Hz over 50 ms messages, so durations are good to about two samples.
TOLERANCE = {
    "time_to_goal_s": 0.11,
    "freeze_seconds": 0.25,
    "collision_stop_seconds": 0.25,
    "path_length_ratio": 0.02,
    "loc_correction_per_m": 0.002,
}
EVERY_SCORE = set(fixtures.TRUTH["run_01"])


def _config(name: str) -> NavConfig:
    return CONFIG.model_copy(update={"namespace": fixtures.RUNS[name].namespace})


def _report(name: str, config: NavConfig | None = None) -> dict:
    return score(fixtures.FIXTURES / f"{name}.mcap", config or _config(name))


def _built(tmp_path: Path, config: NavConfig = CONFIG, **changes: object) -> dict:
    run = dataclasses.replace(fixtures.Run(), **changes)
    return score(fixtures.build(run, tmp_path / "run.mcap"), config)


def _silenced(
    tmp_path: Path, topics: tuple[str, ...], span: tuple[float, float], **changes: object
) -> dict:
    """Score a built run with ``topics`` cut for ``span`` seconds, and no action status."""
    built = fixtures.build(
        dataclasses.replace(fixtures.Run(), action_status=False, **changes), tmp_path / "run.mcap"
    )
    path = tmp_path / "cut.mcap"
    with open(built, "rb") as source, open(path, "wb") as sink:
        writer = Writer(sink)
        writer.start(profile="ros2")
        channels: dict[int, int] = {}
        for schema, channel, message in make_reader(source).iter_messages():
            seconds = message.log_time / 1e9 - fixtures.START_S
            if channel.topic in topics and span[0] < seconds < span[1]:
                continue
            if channel.id not in channels:
                schema_id = writer.register_schema(schema.name, schema.encoding, schema.data)
                channels[channel.id] = writer.register_channel(channel.topic, "cdr", schema_id)
            writer.add_message(
                channels[channel.id], message.log_time, message.data, message.publish_time
            )
        writer.finish()
    return score(path, CONFIG)


def _without(tmp_path: Path, *topics: str, name: str = "run_01") -> dict:
    """Score a copy of a fixture with ``topics`` removed."""
    return _filtered(fixtures.FIXTURES / f"{name}.mcap", tmp_path, *topics)


def _filtered(
    original: Path,
    tmp_path: Path,
    *topics: str,
    rename: dict[str, str] | None = None,
    corrupt: tuple[str, int] | None = None,  # (topic, how many of its messages to break)
    config: NavConfig = CONFIG,
) -> dict:
    path = tmp_path / "filtered.mcap"
    with open(original, "rb") as source, open(path, "wb") as sink:
        writer = Writer(sink)
        writer.start(profile="ros2")
        schemas: dict[int, int] = {}
        channels: dict[int, int] = {}
        broken = 0
        for schema, channel, message in make_reader(source).iter_messages():
            data = message.data
            if corrupt and channel.topic == corrupt[0] and broken < corrupt[1]:
                data, broken = b"\x00\x01", broken + 1
            if channel.topic in topics:
                continue
            if schema.id not in schemas:
                schemas[schema.id] = writer.register_schema(
                    schema.name, schema.encoding, schema.data
                )
            if channel.id not in channels:
                topic = (rename or {}).get(channel.topic, channel.topic)
                channels[channel.id] = writer.register_channel(
                    topic, channel.message_encoding, schemas[schema.id]
                )
            writer.add_message(channels[channel.id], message.log_time, data, message.publish_time)
        writer.finish()
    return score(path, config)


def _check(report: dict, expected: dict[str, float | None]) -> None:
    for name, want in expected.items():
        got = report["scores"][name]
        if want is None:
            assert got["value"] is None, (name, got)
            assert got["status"] == "unavailable", (name, got)
        else:
            assert got["value"] == pytest.approx(want, abs=TOLERANCE.get(name, 0.005)), (name, got)


def _statuses(report: dict, prefix: str = "") -> set[str]:
    return {v["status"] for k, v in report["scores"].items() if k.startswith(prefix)}


@pytest.mark.parametrize("name", sorted(fixtures.TRUTH))
def test_scores_match_the_generator_ground_truth(name: str) -> None:
    _check(_report(name), fixtures.TRUTH[name])


def test_a_clean_run_is_ok_on_every_score() -> None:
    report = _report("run_01")
    assert report["schema"] == "bagel.nav.scores.v1"
    assert set(report["scores"]) == EVERY_SCORE
    assert _statuses(report) == {"ok"}
    assert report["source"]["clock"] == "sim"
    assert report["source"]["duration_s"] == pytest.approx(19.0, abs=0.1)
    assert len(report["source"]["sha256"]) == 64
    assert report["frames"] == {"map": "map", "odom": "odom", "base": "base_footprint"}
    assert report["config"]["robot_radius"] == 0.2
    assert report["events"] == []


@pytest.mark.parametrize("name", sorted(fixtures.RUNS))
def test_every_score_is_a_plain_float_or_none(name: str) -> None:
    for score_name, entry in _report(name)["scores"].items():
        assert entry["value"] is None or type(entry["value"]) is float, (score_name, entry)


def test_a_map_jump_is_an_event_with_its_caveat() -> None:
    report = _report("run_02")
    (event,) = [e for e in report["events"] if e["kind"] == "loc_jump"]
    assert event["t0"] == pytest.approx(8.2, abs=0.1)
    assert event["step_m"] == pytest.approx(0.4, abs=0.001)
    assert "correction" in report["scores"]["loc_jump_count"]["note"]


def test_collision_stops_name_their_polygon_and_explain_the_freezes() -> None:
    events = _report("run_04")["events"]
    stops = [e for e in events if e["kind"] == "collision_stop"]
    assert [e["polygon"] for e in stops] == ["PolygonStop", "PolygonStop"]
    assert [e["t0"] for e in stops] == pytest.approx([5.0, 12.0], abs=0.1)
    assert {e["cause"] for e in events if e["kind"] == "freeze"} == {"collision_monitor"}


def test_stops_inferred_from_velocities_are_degraded_but_agree() -> None:
    twin, degraded = _report("run_04"), _report("run_05")
    for name in ("collision_stop_count", "collision_stop_seconds"):
        score = degraded["scores"][name]
        assert score["status"] == "degraded"
        assert "/collision_monitor_state" in score["missing"]
        assert score["value"] == pytest.approx(twin["scores"][name]["value"], abs=0.3)
    assert degraded["scores"]["freeze_seconds"]["status"] == "degraded"


def test_stops_inferred_from_the_monitor_log(tmp_path: Path) -> None:
    _built(tmp_path, stops=((5.0, 3.0),), collision_state=False, rosout=True)
    report = _filtered(tmp_path / "run.mcap", tmp_path, "/cmd_vel_smoothed")
    score = report["scores"]["collision_stop_seconds"]
    assert score["status"] == "degraded"
    assert "/rosout" in score["used"]
    assert score["value"] == pytest.approx(3.0, abs=0.25)


def test_monitor_log_lines_on_the_system_clock_are_read_on_the_recordings_clock(
    tmp_path: Path,
) -> None:
    # ROS 2 stamps /rosout from the system clock even when everything else is on sim
    # time (a Gazebo recording); those stamps must not stretch or shift the timeline.
    _built(tmp_path, stops=((5.0, 3.0),), collision_state=False, rosout=True,
           rosout_wall_clock=True)  # fmt: skip
    report = _filtered(tmp_path / "run.mcap", tmp_path, "/cmd_vel_smoothed")
    score = report["scores"]["collision_stop_seconds"]
    assert "/rosout" in score["used"]
    assert score["value"] == pytest.approx(3.0, abs=0.25)
    assert report["source"]["clock"] == "sim"


def test_a_localizer_that_starts_just_after_the_recording_is_not_partial(
    tmp_path: Path,
) -> None:
    # A recorder started after localization still records a moment before the localizer's
    # next map -> odom; that moment is the localizer starting, not the error missing.
    clean = _built(tmp_path, amcl_pose=False)["scores"]
    late = _built(tmp_path, amcl_pose=False, map_tf_from=1.0)["scores"]
    for name in ("loc_error_rmse_m", "loc_error_max_m"):
        assert late[name]["status"] == "ok", late[name]
        assert late[name]["value"] == pytest.approx(clean[name]["value"], abs=0.01)


def test_a_localizer_first_heard_four_seconds_in_is_still_starting(tmp_path: Path) -> None:
    # AMCL stamps map -> odom ahead by its transform_tolerance (1 s by default), and a
    # recorder can match AMCL's /tf writer seconds after the others: the TurtleBot3 sample's
    # first map -> odom has landed up to about 4 s into a recording.
    late = _built(tmp_path, amcl_pose=False, map_tf_from=4.0)["scores"]
    assert late["loc_error_rmse_m"]["status"] == "ok", late["loc_error_rmse_m"]


def test_a_localizer_that_starts_late_leaves_the_error_partial(tmp_path: Path) -> None:
    allowance = CONFIG.localizer_start_s
    late = _built(tmp_path, amcl_pose=False, map_tf_from=allowance + 3.0)["scores"]
    score = late["loc_error_rmse_m"]
    assert score["status"] == "degraded"
    assert "of the time" in score["note"]


def test_action_status_recorded_without_a_schema_still_decodes(tmp_path: Path) -> None:
    # ROS 2 Jazzy's recorder writes hidden action topics with an empty schema; the scores
    # must read them as if the schema were there.
    original = fixtures.FIXTURES / "run_01.mcap"
    path = tmp_path / "schemaless.mcap"
    with open(original, "rb") as source, open(path, "wb") as sink:
        writer = Writer(sink)
        writer.start(profile="ros2")
        reader = make_reader(source)
        summary = reader.get_summary()
        channels: dict[int, int] = {}
        for channel in summary.channels.values():  # every channel, with messages or not
            schema = summary.schemas[channel.schema_id]
            bare = channel.topic.endswith("/_action/status")
            schema_id = writer.register_schema(
                schema.name, "" if bare else schema.encoding, b"" if bare else schema.data
            )
            channels[channel.id] = writer.register_channel(
                channel.topic, channel.message_encoding, schema_id
            )
        for _, channel, message in reader.iter_messages():
            writer.add_message(
                channels[channel.id], message.log_time, message.data, message.publish_time
            )
        writer.finish()
    want = {k: (v["value"], v["status"]) for k, v in _report("run_01")["scores"].items()}
    got = {k: (v["value"], v["status"]) for k, v in score(path, CONFIG)["scores"].items()}
    assert got == want


@pytest.mark.parametrize("action", ["NavigateToPose", "NavigateThroughPoses"])
def test_nav2_feedback_recorded_without_a_schema_still_decodes(action: str) -> None:
    from mcap.records import Channel, Schema
    from mcap_ros2._dynamic import serialize_dynamic

    # Encode with the full upstream definition, then decode as an empty-schema channel.
    definition = read._KNOWN_SCHEMAS[f"nav2_msgs/{action}FeedbackMessage"]
    name = f"nav2_msgs/{action}FeedbackMessage"
    encode = serialize_dynamic(name, definition)[name]
    feedback = {
        "number_of_recoveries": 3,
        "distance_remaining": 1.5,
        "current_pose": {"header": {"frame_id": "map"}, "pose": {"position": {"x": 2.0}}},
    }
    data = encode({"goal_id": {"uuid": [7] * 16}, "feedback": feedback})
    schema = Schema(id=1, name=f"nav2_msgs/action/{action}_FeedbackMessage", encoding="", data=b"")
    channel = Channel(id=1, topic="/x/_action/feedback", message_encoding="cdr", schema_id=1,
                      metadata={})  # fmt: skip
    message = read._decoder(schema, channel)(data)
    assert message.feedback.number_of_recoveries == 3
    assert message.feedback.current_pose.pose.position.x == 2.0
    assert message.feedback.distance_remaining == pytest.approx(1.5)


def test_an_undecodable_state_topic_falls_back_to_the_velocities(tmp_path: Path) -> None:
    original = fixtures.FIXTURES / "run_04.mcap"
    report = _filtered(original, tmp_path, corrupt=("/collision_monitor_state", 99))
    score = report["scores"]["collision_stop_count"]
    assert (score["value"], score["status"]) == (2.0, "degraded")
    assert "/collision_monitor_state" in score["missing"]


def test_a_partly_undecodable_topic_degrades_what_was_read_from_it(tmp_path: Path) -> None:
    original = fixtures.FIXTURES / "run_04.mcap"
    report = _filtered(original, tmp_path, corrupt=("/collision_monitor_state", 1))
    score = report["scores"]["collision_stop_count"]
    assert score["status"] == "degraded"
    assert "could not be decoded" in score["note"]
    assert report["scores"]["time_to_goal_s"]["status"] == "ok"


def test_no_collision_source_leaves_stops_unavailable_and_freezes_counted(tmp_path: Path) -> None:
    report = _without(tmp_path, "/collision_monitor_state", "/cmd_vel_smoothed", name="run_04")
    _check(report, {"collision_stop_count": None, "freeze_count": 2})
    assert report["scores"]["freeze_count"]["status"] == "ok"
    assert {e["cause"] for e in report["events"] if e["kind"] == "freeze"} == {"unknown"}


def test_recovery_overlapping_a_freeze_and_behaviour_tree_fallback(tmp_path: Path) -> None:
    changes = {"recovery": (6.0, 3.0, 4.0), "feedback": False}
    for source, topic in (
        ("bt_log", "/behavior_tree_log"),
        ("spin_status", "/spin/_action/status"),
    ):
        score = _built(tmp_path, **changes, **{source: True})["scores"]["recovery_count"]
        assert (score["value"], score["status"], score["used"]) == (1, "degraded", [topic])
    _check(_built(tmp_path, **changes), {"recovery_count": None})


def test_behaviour_tree_transitions_on_the_system_clock_use_the_logs_own_time(
    tmp_path: Path,
) -> None:
    # Nav2 stamps each transition from the system clock and the log message from the node
    # clock (sim time in a simulator); the transition stamps then belong to no clock the
    # recording shares.
    changes = {"recovery": (6.0, 3.0, 4.0), "feedback": False, "bt_log": True}
    report = _built(tmp_path, **changes, bt_wall_clock=True)
    score = report["scores"]["recovery_count"]
    assert (score["value"], score["status"]) == (1, "degraded")
    assert report["source"]["duration_s"] < 100


def test_a_robot_that_only_believes_it_arrived_did_not_reach_the_goal() -> None:
    (event,) = [e for e in _report("run_08")["events"] if e["kind"] == "believed_success"]
    assert event["distance_m"] == pytest.approx(1.0, abs=0.01)


def test_stamped_commands_and_namespaces_score_like_the_clean_run() -> None:
    clean = {k: v["value"] for k, v in _report("run_01")["scores"].items()}
    for name in ("run_09", "run_10"):
        report = _report(name)
        assert {k: v["value"] for k, v in report["scores"].items()} == pytest.approx(clean)
    assert _report("run_10")["scores"]["freeze_count"]["used"][0].startswith("/robot1/")


def test_a_missing_namespace_is_suggested() -> None:
    report = score(fixtures.FIXTURES / "run_10.mcap", CONFIG)
    assert any("namespace=/robot1" in note for note in report["notes"])
    assert "notes" not in _report("run_10")
    assert "notes" not in _report("run_01")


def test_importing_the_package_does_not_load_the_reader() -> None:
    code = (
        "import sys, bagel_mcp.nav.frames;"
        "assert 'bagel_mcp.nav.read' not in sys.modules;"
        "assert 'bagel_mcp.nav.scores' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


def test_scoring_does_not_need_lz4_unless_a_block_uses_it() -> None:
    code = (
        "import sys; sys.modules['lz4'] = None; sys.modules['lz4.frame'] = None;"
        "from bagel_mcp.nav.scores import NavConfig, score;"
        "from scripts import build_nav_fixtures as f;"
        "score(f.FIXTURES / 'run_01.mcap', NavConfig(robot_radius=0.2))"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


def test_ground_truth_in_another_frame_is_not_compared_with_map_poses(tmp_path: Path) -> None:
    report = _built(tmp_path, truth_frame="odom")
    for name in ("loc_error_rmse_m", "loc_error_max_m"):
        assert report["scores"][name]["status"] == "unavailable"
        assert report["scores"][name]["value"] is None
    assert any("/ground_truth/odom" in n and "odom" in n for n in report["notes"])
    assert report["scores"]["goal_reached"]["value"] == 1.0
    assert "/ground_truth/odom" not in report["scores"]["goal_reached"]["used"]


def test_odometry_stated_in_the_map_frame_is_not_used_as_odom_to_base(tmp_path: Path) -> None:
    report = _built(tmp_path, odom_frame_id="map", only_odom=True)
    assert any(n.startswith("/odom:") and "'map'" in n for n in report["notes"])
    for name in ("freeze_count", "path_length_ratio", "loc_jump_count"):
        assert "/odom" not in report["scores"][name]["used"], name


def test_a_localization_pose_in_another_frame_does_not_become_map_to_odom(tmp_path: Path) -> None:
    report = _built(tmp_path, map_tf=False, amcl_pose=True, amcl_frame="odom")
    assert any(n.startswith("/amcl_pose:") and "'odom'" in n for n in report["notes"])
    assert "/amcl_pose" not in report["scores"]["loc_jump_count"]["used"]


def test_a_long_stop_stays_inside_windows_inferred_from_the_requested_motion(
    tmp_path: Path,
) -> None:
    fixtures.build(
        dataclasses.replace(fixtures.Run(), stops=((5.0, 10.0),), collision_state=False),
        tmp_path / "run.mcap",
    )
    sub = tmp_path / "sub"
    sub.mkdir()
    report = _filtered(tmp_path / "run.mcap", sub, "/navigate_to_pose/_action/status")
    _check(report, {"collision_stop_count": 1, "collision_stop_seconds": 10.0})


def test_odometry_of_another_frame_than_the_named_base_is_not_used(tmp_path: Path) -> None:
    config = CONFIG.model_copy(update={"frames": Frames(base="base_link")})
    report = _built(tmp_path, config, only_odom=True, odom_child="camera_link")
    assert any(n.startswith("/odom:") and "'camera_link'" in n for n in report["notes"])
    assert "/odom" not in report["scores"]["path_length_ratio"]["used"]


def test_a_recovery_still_running_at_the_end_is_an_interval() -> None:
    rows = {"bt_log": [(3.0, "Wait", "IDLE", "RUNNING")]}
    context = SimpleNamespace(rec=SimpleNamespace(get=lambda k: rows.get(k, []), duration_s=20.0))
    assert recovery_intervals(context) == [(3.0, 20.0)]


def test_header_stamps_win_over_a_recorder_clock_that_disagrees(tmp_path: Path) -> None:
    report = _built(tmp_path, wall_log_offset_s=1_700_000_000.0, stops=((5.0, 3.0),))
    assert report["source"]["clock"] == "sim"
    assert report["source"]["duration_s"] == pytest.approx(22.0, abs=0.1)
    _check(report, {"time_to_goal_s": 20.0, "collision_stop_seconds": 3.0, "goal_reached": 1.0})


def test_one_clock_when_only_the_map_correction_is_stamped(tmp_path: Path) -> None:
    run = dataclasses.replace(
        fixtures.Run(), wall_log_offset_s=1_700_000_000.0, truth=False, odometry=False
    )
    path = fixtures.build(run, tmp_path / "run.mcap")
    report = _filtered(path, tmp_path, "/plan", "/scan")
    assert report["source"]["duration_s"] == pytest.approx(19.0, abs=0.1)
    assert report["source"]["clock"] == "wall"


def test_a_future_dated_map_correction_takes_effect_when_it_was_published(tmp_path: Path) -> None:
    report = _built(tmp_path, tf_future_s=1.0, jump=0.4, distance=3.6)
    (event,) = [e for e in report["events"] if e["kind"] == "loc_jump"]
    assert event["t0"] == pytest.approx(8.2, abs=0.1)
    assert report["source"]["duration_s"] == pytest.approx(17.4, abs=0.1)


def test_only_odometry_scores_nothing_that_needs_more() -> None:
    report = _report("run_11")
    assert _statuses(report) == {"unavailable"}
    assert all(v["value"] is None and v["missing"] for v in report["scores"].values())


def test_an_empty_recording_is_all_unavailable_not_an_error() -> None:
    report = _report("run_12")
    assert set(report["scores"]) == EVERY_SCORE
    assert _statuses(report) == {"unavailable"}
    assert report["source"]["duration_s"] == 0.0
    assert all(v["value"] is None for v in report["scores"].values())


# -- design table 1.3: what each missing input does ---------------------------------


def test_without_action_status_windows_are_inferred(tmp_path: Path) -> None:
    report = _without(tmp_path, "/navigate_to_pose/_action/status")
    for prefix in ("freeze", "path_", "time_to_goal", "goal", "collision"):
        assert _statuses(report, prefix) == {"degraded"}, prefix
    _check(report, {"goal_reached": 1.0, "time_to_goal_s": 16.0, "path_dev_max_m": fixtures.LANE})


def test_without_status_or_goal_source_the_goal_is_unavailable(tmp_path: Path) -> None:
    report = _without(tmp_path, "/navigate_to_pose/_action/status", "/plan")
    _check(report, {"goal_reached": None, "time_to_goal_s": None})


def test_without_a_plan_the_goal_position_is_not_verified(tmp_path: Path) -> None:
    report = _without(tmp_path, "/plan")
    _check(report, {"path_dev_max_m": None, "path_length_ratio": None, "goal_reached": 1.0})
    assert report["scores"]["goal_reached"]["status"] == "degraded"
    assert "/plan" in report["scores"]["path_dev_max_m"]["missing"]


@pytest.mark.parametrize("topic", ["/received_global_plan", "/transformed_global_plan"])
def test_fallback_plan_topics_are_degraded(tmp_path: Path, topic: str) -> None:
    score = _built(tmp_path, plan_topic=topic)["scores"]["path_dev_p95_m"]
    assert score["status"] == "degraded"
    assert topic in score["used"]
    assert score["value"] == pytest.approx(fixtures.LANE, abs=0.001)


def test_a_plan_in_the_base_frame_stays_where_it_was_published(tmp_path: Path) -> None:
    report = _built(tmp_path, plan_topic="/transformed_global_plan", base_plan=True, plan_once=True)
    # The plan is a line across the start: the robot ends 4 m beyond it.
    assert report["scores"]["path_dev_max_m"]["value"] == pytest.approx(4.0, abs=0.01)


def test_a_goal_window_with_nothing_to_judge_it_leaves_the_goals_unknown(tmp_path: Path) -> None:
    report = _silenced(tmp_path, QUIET, (6.0, 13.0), plan_once=True)
    _check(report, {"goal_reached": None, "goals_reached_fraction": None})
    assert "1 of 2" in report["scores"]["goals_reached_fraction"]["note"]


def test_without_map_to_odom_localization_falls_back_to_pose_messages(tmp_path: Path) -> None:
    report = _built(tmp_path, map_tf=False, amcl_pose=True, jump=0.4, distance=3.6)
    assert _statuses(report, "loc_") == {"degraded"}
    _check(report, {"loc_jump_count": 1, "loc_jump_max_m": 0.4})


def test_without_map_to_odom_or_pose_messages(tmp_path: Path) -> None:
    report = _built(tmp_path, map_tf=False)
    _check(report, {"loc_jump_count": None, "loc_error_max_m": None, "path_dev_max_m": None})
    assert "/tf map->odom" in report["scores"]["loc_jump_count"]["missing"]


def test_without_odom_speed_comes_from_tf(tmp_path: Path) -> None:
    report = _without(tmp_path, "/odom", name="run_04")
    _check(report, {"freeze_count": 2, "loc_correction_per_m": 0.0, "path_length_ratio": 1.0})


def test_without_odom_or_tf_nothing_moves(tmp_path: Path) -> None:
    report = _without(tmp_path, "/odom", "/tf")
    _check(report, {"freeze_count": None, "loc_correction_per_m": None, "loc_jump_count": None})


def test_without_ground_truth_the_believed_pose_judges_the_goal(tmp_path: Path) -> None:
    report = _without(tmp_path, "/ground_truth/odom", name="run_08")
    _check(report, {"loc_error_rmse_m": None, "goal_reached": 1.0})
    assert report["scores"]["goal_reached"]["status"] == "ok"


def test_obstacle_distance_needs_a_scan_and_a_radius(tmp_path: Path) -> None:
    _check(_without(tmp_path, "/scan"), {"min_obstacle_distance_m": None})
    score = _report("run_01", NavConfig())["scores"]["min_obstacle_distance_m"]
    assert (score["value"], score["missing"]) == (None, ["config robot_radius"])


def test_configured_frame_names_are_followed(tmp_path: Path) -> None:
    config = NavConfig(frames={"map": "world", "odom": "wheel_odom"})
    report = _built(tmp_path, config, frames=("world", "wheel_odom"), jump=0.4, distance=3.6)
    _check(report, {"loc_jump_count": 1, "loc_correction_per_m": 0.4 / 3.6})
    assert report["frames"] == {"map": "world", "odom": "wheel_odom", "base": "base_footprint"}


def test_each_goal_gets_its_own_window() -> None:
    rows = [
        (0.0, b"old", 4, -30.0),  # finished before the recording began
        (1.0, b"a", 2, 1.0),
        (5.0, b"a", 4, 1.0),
        (6.0, b"b", 2, 6.0),
        (6.0, b"a", 4, 1.0),
        (9.0, b"b", 6, 6.0),
        (10.0, b"c", 2, 10.0),  # still running when the recording ends
    ]
    windows = goal_windows(rows, 12.0)
    assert [(w.start, w.end, w.outcome) for w in windows] == [
        (1.0, 5.0, 4),
        (6.0, 9.0, 6),
        (10.0, 12.0, None),
    ]


def test_a_recovery_that_ended_before_the_recording_is_not_counted(tmp_path: Path) -> None:
    changes = {"feedback": False, "old_spin": True}
    _check(_built(tmp_path, **changes), {"recovery_count": 0})
    spun = _built(tmp_path, recovery=(6.0, 3.0, 4.0), spin_status=True, **changes)
    _check(spun, {"recovery_count": 1})


def test_a_goal_no_pose_could_be_compared_with_is_unknown_not_missed(tmp_path: Path) -> None:
    report = _built(tmp_path, map_tf=False, truth=False, action_status=False)
    _check(report, {"goal_reached": None, "goals_reached_fraction": None})


@pytest.mark.parametrize(("distance", "reached"), [(4.0, 1.0), (2.0, 0.0)])
def test_a_goal_in_odometry_coordinates_is_judged_with_ground_truth_recorded(
    tmp_path: Path, distance: float, reached: float
) -> None:
    report = _built(tmp_path, odom_plan=True, distance=distance)
    _check(report, {"goal_reached": reached})
    assert report["scores"]["goal_reached"]["status"] == "degraded"
    assert "believed pose" in report["scores"]["goal_reached"]["note"]
    kinds = [e["kind"] for e in report["events"]]
    assert kinds == ([] if reached else ["success_outside_tolerance"])


def test_a_goal_published_for_the_next_window_is_not_taken() -> None:
    rows = [(9.9, "map", (1.0, 0.0)), (10.5, "map", (9.0, 0.0))]
    first, second = Window(10.0, 10.4), Window(10.5, 14.0)
    assert published_goal(rows, first, None) == ("map", (1.0, 0.0))
    assert published_goal(rows, second, first) == ("map", (9.0, 0.0))


def test_an_earlier_goals_publication_does_not_serve_a_goal_without_one() -> None:
    rows = [(9.9, "map", (1.0, 0.0))]
    assert published_goal(rows, Window(10.5, 14.0), Window(10.0, 10.4)) is None


def test_the_previous_goals_plan_is_not_the_next_goals_plan() -> None:
    plans = Plans("plan", [(9.8, "map", []), (10.6, "map", [])])
    assert [row[0] for row in plans.between(Window(10.5, 14.0))] == [10.6]
    assert [row[0] for row in plans.between(Window(10.5, 14.0, inferred=True))] == [9.8, 10.6]


def test_without_a_robot_pose_a_correction_has_no_distance(tmp_path: Path) -> None:
    report = _built(tmp_path, odometry=False, jump=0.4, distance=3.6)
    names = ("loc_jump_count", "loc_jump_max_m", "loc_correction_per_m")
    _check(report, dict.fromkeys(names) | {"loc_jump_max_deg": 0.0})
    assert "/odom" in report["scores"]["loc_jump_count"]["missing"]


def _sqlite_bag(tmp_path: Path, break_odom_message: int | None = None) -> Path:
    """Convert run_04 to a ROS 2 sqlite bag, optionally breaking one /odom message."""
    pytest.importorskip("rosbags")
    target = tmp_path / "bag"
    odom = 0
    with (
        open(fixtures.FIXTURES / "run_04.mcap", "rb") as source,
        bags.open_writer(target, 2) as writer,
    ):
        added: set[str] = set()
        for schema, channel, message in make_reader(source).iter_messages():
            if "_Feedback" in schema.name:  # the test writer cannot declare action types
                continue
            if channel.topic not in added:
                kind = TopicInfo(channel.topic, schema.name, 0, "cdr", schema.data.decode())
                writer.add_topic(kind)
                added.add(channel.topic)
            data = message.data
            if channel.topic == "/odom":
                odom += 1
                if odom == break_odom_message:
                    data = b"\x00\x01"
            writer.write(channel.topic, message.log_time, data)
    return target


def test_a_ros2_sqlite_bag_scores_like_the_mcap(tmp_path: Path) -> None:
    target = _sqlite_bag(tmp_path)
    report = score(target, CONFIG)
    assert "notes" not in report
    _check(report, fixtures.TRUTH["run_04"])
    _check(score(next(target.glob("*.db3")), CONFIG), {"freeze_count": 2})


def test_one_malformed_bag_message_does_not_lose_the_ones_after_it(tmp_path: Path) -> None:
    report = score(_sqlite_bag(tmp_path, break_odom_message=200), CONFIG)
    assert report["notes"] == ["/odom: some messages could not be decoded"]
    _check(report, {"freeze_count": 2, "freeze_seconds": 7.0, "goal_reached": 1.0})
    assert report["scores"]["freeze_count"]["status"] == "degraded"


# -- inputs that cover only part of the drive ---------------------------------------


def test_odometry_that_ends_before_the_goal_measures_nothing(tmp_path: Path) -> None:
    report = _built(tmp_path, ends=(("odom", 0.2),))
    names = ("freeze_count", "freeze_seconds", "path_dev_max_m", "path_length_ratio")
    _check(report, dict.fromkeys((*names, "loc_correction_per_m")))


def test_odometry_for_half_the_goal_is_not_reported_as_the_whole(tmp_path: Path) -> None:
    report = _built(tmp_path, ends=(("odom", 9.0),))
    _check(report, {"path_length_ratio": None, "loc_correction_per_m": None})
    for name in ("freeze_count", "path_dev_max_m", "loc_error_max_m"):
        score = report["scores"][name]
        assert score["status"] == "degraded", name
        assert "of the time" in score["note"], name


def test_a_dropout_in_odometry_is_not_filled_in(tmp_path: Path) -> None:
    _built(tmp_path)
    path = tmp_path / "gap.mcap"
    with open(tmp_path / "run.mcap", "rb") as source, open(path, "wb") as sink:
        writer = Writer(sink)
        writer.start(profile="ros2")
        channels: dict[int, int] = {}
        for schema, channel, message in make_reader(source).iter_messages():
            seconds = message.log_time / 1e9 - fixtures.START_S
            if channel.topic in ("/odom", "/tf") and 5.0 < seconds < 13.0:
                continue
            if channel.id not in channels:
                schema_id = writer.register_schema(schema.name, schema.encoding, schema.data)
                channels[channel.id] = writer.register_channel(channel.topic, "cdr", schema_id)
            writer.add_message(
                channels[channel.id], message.log_time, message.data, message.publish_time
            )
        writer.finish()
    report = score(path, CONFIG)
    _check(report, {"path_length_ratio": None, "loc_correction_per_m": None})
    assert "of the time" in report["scores"]["path_dev_max_m"]["note"]


def test_distance_is_not_counted_across_an_odometry_dropout() -> None:
    before = [(t / 10, (t / 10, 0.0, 0.0)) for t in range(0, 21)]
    after = [(t / 10, (100.0 + t / 10, 0.0, 0.0)) for t in range(40, 61)]
    context = SimpleNamespace(
        odom_base=frames.Track(before + after),
        samples=lambda start, end: [start + i * 0.1 for i in range(round((end - start) / 0.1) + 1)],
    )
    travelled = _travel(context, 0.0, 6.0, SimpleNamespace(check=lambda: None))
    assert travelled == pytest.approx(4.0, abs=0.7)


def test_behaviour_tree_transitions_keep_their_own_times() -> None:
    def at(sec: int) -> SimpleNamespace:
        return SimpleNamespace(sec=sec, nanosec=0)

    def change(sec: int, before: str, after: str) -> SimpleNamespace:
        return SimpleNamespace(
            timestamp=at(sec), node_name="Wait", previous_status=before, current_status=after
        )

    batch = SimpleNamespace(
        timestamp=at(10),
        event_log=[change(3, "IDLE", "RUNNING"), change(8, "RUNNING", "SUCCESS")],
    )
    rows = list(read._behavior_tree(batch))
    assert [row[1] for row in rows] == [3.0, 8.0]


def test_obstacle_distance_says_when_scans_stop_early(tmp_path: Path) -> None:
    score = _built(tmp_path, ends=(("scan", 9.0),))["scores"]["min_obstacle_distance_m"]
    assert score["status"] == "degraded"
    assert "of the time" in score["note"]


def test_stops_cannot_be_inferred_without_commands_during_the_goal(tmp_path: Path) -> None:
    report = _built(tmp_path, collision_state=False, ends=(("smoothed", 0.2),))
    _check(report, {"collision_stop_count": None, "collision_stop_seconds": None})


def test_an_output_that_stops_being_recorded_is_not_a_stop(tmp_path: Path) -> None:
    report = _built(tmp_path, collision_state=False, ends=(("cmd", 9.0),))
    score = report["scores"]["collision_stop_count"]
    assert (score["value"], score["status"]) == (0.0, "degraded")
    assert "of the time" in score["note"]


def test_an_inferred_stop_ends_when_its_input_goes_quiet_and_motion_resumes(tmp_path: Path) -> None:
    run = {"collision_state": False, "stops": ((5.0, 3.0),), "ends": (("smoothed", 6.0),)}
    report = _built(tmp_path, **run)
    # The input is last heard at 6 s and counts as quiet from 6.5 s; motion resumes at 8 s.
    _check(report, {"collision_stop_count": 1, "collision_stop_seconds": 1.5})
    assert report["scores"]["collision_stop_seconds"]["value"] < 2.0


def test_an_output_never_recorded_leaves_stops_unavailable(tmp_path: Path) -> None:
    report = _built(tmp_path, collision_state=False, ends=(("cmd", -1.0),))
    _check(report, {"collision_stop_count": None, "collision_stop_seconds": None})


def test_a_goal_without_a_plan_makes_the_path_scores_partial(tmp_path: Path) -> None:
    report = _silenced(tmp_path, QUIET, (6.0, 13.0), plan_once=True)
    for name in ("path_dev_max_m", "path_length_ratio"):
        score = report["scores"][name]
        assert score["status"] == "degraded", name
        assert "of the time" in score["note"], name


def test_overlapping_goals_do_not_count_the_same_stop_twice(tmp_path: Path) -> None:
    report = _built(tmp_path, through_goal=True, stops=((5.0, 3.0), (12.0, 4.0)))
    _check(report, fixtures.TRUTH["run_04"] | {"time_to_goal_s": 23.5})


# -- configuration, bounds, determinism ----------------------------------------------


def test_topic_names_can_be_overridden(tmp_path: Path) -> None:
    config = NavConfig(topics={"plan": "/my_plan"})
    _check(_built(tmp_path, config, plan_topic="/my_plan"), {"path_dev_max_m": fixtures.LANE})


def test_the_only_topic_of_a_type_is_found_under_another_name(tmp_path: Path) -> None:
    original = fixtures.FIXTURES / "run_01.mcap"
    report = _filtered(original, tmp_path, rename={"/scan": "/front_scan"})
    assert "/front_scan" in report["scores"]["min_obstacle_distance_m"]["used"]


def test_an_overridden_topic_that_is_missing_is_not_replaced(tmp_path: Path) -> None:
    config = NavConfig(topics={"scan": "/no_such_scan"}, robot_radius=0.2)
    score = _report("run_01", config)["scores"]["min_obstacle_distance_m"]
    assert (score["value"], score["missing"]) == (None, ["/no_such_scan"])


@pytest.mark.parametrize(
    "bad", [{"jump_meters": 1.0}, {"topics": {"lidar": "/scan"}}, {"sample_hz": 0}]
)
def test_the_config_is_closed(bad: dict) -> None:
    with pytest.raises(pydantic.ValidationError):
        NavConfig.model_validate(bad)


@pytest.mark.parametrize(
    "limit", [{"max_messages": 100}, {"max_bytes": 1000}, {"max_duration_s": 5}]
)
def test_an_oversized_recording_stops_with_a_typed_error(limit: dict) -> None:
    with pytest.raises(RecordingTooLargeError):
        _report("run_01", NavConfig(**limit))


def test_a_spent_time_budget_leaves_scores_unavailable() -> None:
    report = _report("run_04", NavConfig(time_budget_s=0, robot_radius=0.2))
    for name in ("path_dev_max_m", "collision_stop_count", "min_obstacle_distance_m"):
        assert report["scores"][name]["value"] is None, name
        assert "time budget" in report["scores"][name]["note"], name


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "cache"
    monkeypatch.setattr(settings, "CACHE_DIRECTORY", str(directory))
    return directory


def _compressed(path: Path, content: bytes) -> Path:
    path.write_bytes(zstandard.ZstdCompressor().compress(content))
    return path


def test_a_compressed_recording_scores_like_the_plain_one(tmp_path: Path, cache: Path) -> None:
    content = (fixtures.FIXTURES / "run_01.mcap").read_bytes()
    report = score(_compressed(tmp_path / "run.mcap.zstd", content), CONFIG)
    _check(report, fixtures.TRUTH["run_01"])


@pytest.mark.parametrize("name", ["run.mcap.zstd", "run.db3.zstd", "bag/run_0.mcap.zstd"])
def test_nothing_is_expanded_past_max_bytes(tmp_path: Path, cache: Path, name: str) -> None:
    (tmp_path / "bag").mkdir()
    path = _compressed(tmp_path / name, bytes(10_000_000))
    with pytest.raises(RecordingTooLargeError):
        score(path.parent if path.parent.name == "bag" else path, NavConfig(max_bytes=10_000))
    assert not cache.exists()


def _bag(path: Path, version: int, compression: object) -> Path:
    """Write 2000 highly compressible odometry messages (their content is never decoded)."""
    pytest.importorskip("rosbags")
    kind, encoding = (
        ("nav_msgs/Odometry", "ros1") if version == 1 else ("nav_msgs/msg/Odometry", "cdr")
    )
    with bags.open_writer(path, version, compression=compression) as writer:
        writer.add_topic(TopicInfo("/odom", kind, 0, encoding))
        for i in range(2000):
            writer.write("/odom", 1_000_000_000 + i, bytes(720))
    return path


def test_a_compressed_ros1_bag_is_bounded_by_its_uncompressed_size(tmp_path: Path) -> None:
    path = _bag(tmp_path / "run.bag", 1, "bz2")
    assert path.stat().st_size < 100_000
    with pytest.raises(RecordingTooLargeError):
        score(path, NavConfig(max_bytes=200_000))


@pytest.mark.parametrize(
    ("name", "version", "compression"),
    [("run.bag", 1, "bz2"), ("run.bag", 1, "lz4"), ("bag", 2, ("message", "zstd"))],
)
def test_no_compressed_block_is_expanded_past_the_block_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    version: int,
    compression: object,
) -> None:
    path = _bag(tmp_path / name, version, compression)
    monkeypatch.setattr(read, "MAX_CHUNK_BYTES", 500)
    with pytest.raises(RecordingTooLargeError):
        score(path, CONFIG)


@pytest.mark.parametrize("compression", ["zstd", "lz4", "bz2"])
def test_a_block_is_measured_by_what_it_expands_to_not_what_it_declares(compression: str) -> None:
    packers = {
        "zstd": zstandard.ZstdCompressor().compress,
        "lz4": lz4.frame.compress,
        "bz2": bz2.compress,
    }
    data = packers[compression](bytes(10_000))
    assert read.expanded_size(compression, data, 20_000) == 10_000
    with pytest.raises(RecordingTooLargeError):
        read.expanded_size(compression, data, 1000)


def _unindexed(tmp_path: Path) -> Path:
    """Copy run_01 without a summary section, as a recorder that crashed leaves it."""
    path = tmp_path / "unindexed.mcap"
    with open(fixtures.FIXTURES / "run_01.mcap", "rb") as source, open(path, "wb") as sink:
        writer = Writer(
            sink,
            index_types=IndexType.NONE,
            repeat_schemas=False,
            repeat_channels=False,
            use_statistics=False,
            use_summary_offsets=False,
        )
        writer.start(profile="ros2")
        channels: dict[int, int] = {}
        for schema, channel, message in make_reader(source).iter_messages():
            if channel.id not in channels:
                schema_id = writer.register_schema(schema.name, schema.encoding, schema.data)
                channels[channel.id] = writer.register_channel(channel.topic, "cdr", schema_id)
            writer.add_message(
                channels[channel.id], message.log_time, message.data, message.publish_time
            )
        writer.finish()
    with open(path, "rb") as stream:
        assert not (make_reader(stream).get_summary() or Summary()).channels
    return path


def test_an_unindexed_recording_scores_like_the_indexed_one(tmp_path: Path) -> None:
    report = score(_unindexed(tmp_path), CONFIG)
    _check(report, {"time_to_goal_s": 17.0, "path_dev_max_m": fixtures.LANE})


@pytest.mark.parametrize("limit", [{"max_messages": 100}, {"max_bytes": 1000}])
def test_finding_the_topics_of_an_unindexed_recording_is_bounded(
    tmp_path: Path, limit: dict
) -> None:
    config = NavConfig(topics={role: "/absent" for role in ROLES}, **limit)
    with pytest.raises(RecordingTooLargeError):
        score(_unindexed(tmp_path), config)


def test_an_oversized_chunk_of_an_unindexed_recording_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "MAX_CHUNK_BYTES", 1000)
    with pytest.raises(RecordingTooLargeError):
        score(_unindexed(tmp_path), CONFIG)


@pytest.mark.parametrize("content", [None, b"not a recording"])
def test_an_unreadable_recording_is_a_typed_error(tmp_path: Path, content: bytes | None) -> None:
    path = tmp_path / "bad.mcap"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(RecordingError):
        score(path, CONFIG)


def test_the_same_bytes_give_the_same_report() -> None:
    assert json.dumps(_report("run_04")) == json.dumps(_report("run_04"))


def test_the_library_does_not_import_the_sinks() -> None:
    code = (
        "import sys, bagel_mcp.nav, bagel_mcp.nav.__main__;"
        "assert not [m for m in sys.modules if m.startswith('bagel_mcp.sink')]"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


def test_cli_prints_the_report_after_a_recording_hint() -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "bagel_mcp.nav", "score", str(fixtures.FIXTURES / "run_05.mcap")],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(done.stdout)["schema"] == "bagel.nav.scores.v1"
    assert "record next time" in done.stderr
    assert "/collision_monitor_state" in done.stderr


def test_cli_reports_a_bad_config_without_a_traceback(tmp_path: Path) -> None:
    config = tmp_path / "c.yaml"
    config.write_text("nope: 1\n")
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "bagel_mcp.nav", "score", "x.mcap", "--config", str(config)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2
    assert "Traceback" not in done.stderr


def test_ground_truth_for_part_of_the_drive_makes_localization_error_degraded(
    tmp_path: Path,
) -> None:
    report = _built(tmp_path, ends=(("truth", 9.0),))
    for name in ("loc_error_rmse_m", "loc_error_max_m"):
        score_ = report["scores"][name]
        assert score_["status"] == "degraded", name
        assert "of the time" in score_["note"], name


def _cut_after(tmp_path: Path, seconds: float, until: float, *, indexed: bool = True) -> Path:
    """A built run cut at ``seconds``, then one unrelated message at ``until`` seconds."""
    built = fixtures.build(fixtures.Run(), tmp_path / "run.mcap")
    path = tmp_path / "cut.mcap"
    with open(built, "rb") as source, open(path, "wb") as sink:
        writer = (
            Writer(sink)
            if indexed
            else Writer(
                sink,
                index_types=IndexType.NONE,
                repeat_schemas=False,
                repeat_channels=False,
                use_statistics=False,
                use_summary_offsets=False,
            )
        )
        writer.start(profile="ros2")
        channels: dict[int, int] = {}
        for schema, channel, message in make_reader(source).iter_messages():
            if message.log_time / 1e9 - fixtures.START_S > seconds:
                continue
            if channel.id not in channels:
                schema_id = writer.register_schema(schema.name, schema.encoding, schema.data)
                channels[channel.id] = writer.register_channel(channel.topic, "cdr", schema_id)
            writer.add_message(
                channels[channel.id], message.log_time, message.data, message.publish_time
            )
        schema_id = writer.register_schema("std_msgs/msg/String", "ros2msg", b"string data")
        other = writer.register_channel("/heartbeat", "cdr", schema_id)
        stamp = round((fixtures.START_S + until) * 1e9)
        writer.add_message(other, stamp, b"\x00\x01\x00\x00\x01\x00\x00\x00\x00", stamp)
        writer.finish()
    return path


def test_the_recording_lasts_as_long_as_any_of_its_messages(tmp_path: Path) -> None:
    report = score(_cut_after(tmp_path, seconds=10.0, until=60.0), CONFIG)
    assert report["source"]["duration_s"] == pytest.approx(60.0, abs=0.5)
    for name in ("loc_error_rmse_m", "loc_error_max_m"):
        assert report["scores"][name]["status"] == "degraded", name


def test_a_robot_still_turning_at_the_goal_has_not_arrived() -> None:
    def speed(t: float) -> tuple[float, float]:
        return (0.0, 1.0 if t < 3.0 else 0.0)  # no forward speed, turning for 3 s

    context = SimpleNamespace(
        config=NavConfig(),
        samples=lambda start, end: [start + i * 0.1 for i in range(round((end - start) / 0.1) + 1)],
        speed=speed,
    )
    arrival = _inferred_arrival(
        context,
        lambda frame, t: (1.0, 0.0, 0.0),
        ("map", (1.0, 0.0, 0.0)),
        (0.0, 10.0),
        SimpleNamespace(check=lambda: None),
    )
    assert arrival.reached
    assert arrival.seconds == pytest.approx(3.0, abs=0.15)


def test_a_recording_of_unrelated_topics_still_has_its_length_and_bound(tmp_path: Path) -> None:
    path = tmp_path / "idle.mcap"
    with open(path, "wb") as sink:
        writer = Writer(sink)
        writer.start(profile="ros2")
        schema_id = writer.register_schema("std_msgs/msg/String", "ros2msg", b"string data")
        channel = writer.register_channel("/heartbeat", "cdr", schema_id)
        for seconds in (0, 100):
            stamp = round((fixtures.START_S + seconds) * 1e9)
            writer.add_message(channel, stamp, b"\x00\x01\x00\x00\x01\x00\x00\x00\x00", stamp)
        writer.finish()
    assert score(path, CONFIG)["source"]["duration_s"] == pytest.approx(100.0, abs=0.5)
    with pytest.raises(RecordingTooLargeError, match="max_duration_s"):
        score(path, NavConfig(max_duration_s=5))


def test_a_renamed_topic_is_not_also_found_by_type_for_another_role() -> None:
    available = {
        "/smooth": "geometry_msgs/msg/Twist",
        "/odom": "nav_msgs/msg/Odometry",
    }
    found, _ = read.resolve(available, {"cmd_vel_smoothed": "/smooth"}, "")
    assert found["cmd_vel_smoothed"] == "/smooth"
    assert "cmd_vel" not in found


def test_an_accept_stamp_is_dropped_when_times_are_on_the_recorders_clock() -> None:
    rows = [("status", None, 1_700_000_001.0, (b"g", 4, 10.5))]
    ((_, when, payload),) = read._on_one_clock(rows)
    assert when == 1_700_000_001.0
    assert payload == (b"g", 4, None)  # 10.5 is on another clock; it must not be compared


def test_a_goal_taken_from_a_base_frame_plan_is_moved_to_odom() -> None:
    window = Window(1.0, 5.0)
    rows = [(0.5, "base_footprint", [(0.0, 0.0), (2.0, 0.0)])]
    context = SimpleNamespace(
        windows=[window],
        base="base_footprint",
        topic=lambda role: "/" + role,
        rec=SimpleNamespace(get=lambda key: []),
        config=NavConfig(),
        odom_base=frames.Track([(0.0, (5.0, 0.0, 0.0)), (10.0, (5.0, 0.0, 0.0))]),
    )
    planned = SimpleNamespace(role="plan", between=lambda w: rows)
    goal = _goal_of(context, planned, 0, Source())
    assert goal is not None
    assert goal[0] == "odom"
    assert goal[1] == pytest.approx((7.0, 0.0))


def _recoveries(rows: list[tuple]) -> dict:
    context = SimpleNamespace(
        rec=SimpleNamespace(get=lambda key: rows if key == "feedback" else []),
        topic=lambda role: "/" + role,
    )
    return recovery(context)["recovery_count"]


def test_recoveries_before_the_first_feedback_are_not_counted_as_recorded() -> None:
    steady = _recoveries([(1.0, b"g", 3), (2.0, b"g", 3)])
    assert (steady["value"], steady["status"]) == (0.0, "degraded")
    assert "3" in steady["note"]
    grew = _recoveries([(1.0, b"g", 3), (5.0, b"g", 4)])
    assert grew["value"] == 1.0
    fresh = _recoveries([(1.0, b"g", 0), (5.0, b"g", 2)])
    assert (fresh["value"], fresh["status"]) == (2.0, "ok")


def test_ground_truth_of_another_frame_than_the_named_base_is_not_compared(tmp_path: Path) -> None:
    config = CONFIG.model_copy(update={"frames": Frames(base="base_footprint")})
    report = _built(tmp_path, config, truth_child="camera_link")
    assert any(
        n.startswith("/ground_truth/odom:") and "'camera_link'" in n for n in report["notes"]
    )
    for name in ("loc_error_rmse_m", "loc_error_max_m"):
        assert report["scores"][name]["status"] == "unavailable", name


def test_an_unindexed_recording_also_lasts_as_long_as_any_message(tmp_path: Path) -> None:
    path = _cut_after(tmp_path, seconds=10.0, until=60.0, indexed=False)
    assert score(path, CONFIG)["source"]["duration_s"] == pytest.approx(60.0, abs=0.5)
