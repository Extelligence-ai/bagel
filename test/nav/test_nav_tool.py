"""The ``score_navigation`` MCP tool returns the scores report and fails like the other tools."""

import json
from pathlib import Path

import pytest

from bagel_mcp import server
from bagel_mcp.nav.scores import NavConfig, score
from scripts import build_nav_fixtures as fixtures

RUN = fixtures.FIXTURES / "run_04.mcap"


def test_the_tool_returns_the_report_for_a_fixture() -> None:
    report = server.score_navigation(str(RUN), {"robot_radius": 0.2})
    assert report == score(RUN, NavConfig(robot_radius=0.2))
    assert report["schema"] == "bagel.nav.scores.v1"
    assert report["scores"]["collision_stop_count"]["value"] == 2.0
    json.dumps(report)  # the client receives it as JSON


def test_a_recording_with_no_navigation_is_all_unavailable_with_what_to_record() -> None:
    report = server.score_navigation(str(fixtures.FIXTURES / "run_12.mcap"))
    scores = report["scores"].values()
    assert {entry["status"] for entry in scores} == {"unavailable"}
    assert all(entry["value"] is None and entry["missing"] for entry in scores)


def test_a_leading_tilde_is_expanded_like_the_other_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "run.mcap").write_bytes(RUN.read_bytes())
    report = server.score_navigation("~/run.mcap")
    assert report["scores"]["collision_stop_count"]["value"] == 2.0


@pytest.mark.parametrize("path", ["/does/not/exist.mcap", "relative/nope.bag", "\x00null", ""])
def test_a_bad_path_is_a_controlled_error(path: str) -> None:
    with pytest.raises((ValueError, OSError)):
        server.score_navigation(path)


def test_an_unreadable_recording_is_an_error_not_a_report(tmp_path: Path) -> None:
    junk = tmp_path / "junk.mcap"
    junk.write_bytes(b"not a recording")
    with pytest.raises(ValueError, match="junk.mcap|recording"):
        server.score_navigation(str(junk))


def test_a_recording_over_a_bound_is_refused() -> None:
    with pytest.raises(ValueError, match="max_messages"):
        server.score_navigation(str(RUN), {"max_messages": 10})


def test_an_invalid_config_is_refused() -> None:
    with pytest.raises(ValueError, match="Invalid navigation config"):
        server.score_navigation(str(RUN), {"no_such_field": 1})


@pytest.mark.parametrize("path", ["", "   ", "\t\n"])
def test_an_empty_path_is_refused_not_read_as_the_working_directory(path: str) -> None:
    with pytest.raises(ValueError, match="path"):
        server.score_navigation(path)
