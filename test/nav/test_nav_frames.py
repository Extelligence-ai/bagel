import math

import pytest

from bagel_mcp.nav import frames


def test_compose_applies_the_parent_rotation_to_the_child_translation() -> None:
    assert frames.compose((1.0, 0.0, math.pi / 2), (2.0, 0.0, 0.0)) == pytest.approx(
        (1.0, 2.0, math.pi / 2)
    )


def test_inverse_undoes_compose() -> None:
    pose = (1.0, -2.0, 0.7)
    assert frames.compose(pose, frames.inverse(pose)) == pytest.approx((0.0, 0.0, 0.0))


def test_wrap_angle_stays_within_half_a_turn() -> None:
    assert frames.wrap_angle(math.radians(350)) == pytest.approx(math.radians(-10))


def test_track_interpolates_across_the_shortest_turn() -> None:
    track = frames.Track(
        [(1.0, (1.0, 0.0, math.radians(-170))), (0.0, (0.0, 0.0, math.radians(170)))]
    )
    x, _, yaw = track.interpolate(0.5)
    assert x == pytest.approx(0.5)
    assert abs(yaw) == pytest.approx(math.pi)


def test_track_holds_its_ends_only_briefly() -> None:
    track = frames.Track([(0.0, (0.0, 0.0, 0.0)), (1.0, (1.0, 0.0, 0.0))])
    assert track.interpolate(1.3) == (1.0, 0.0, 0.0)
    assert track.interpolate(2.0) is None
    assert track.interpolate(-2.0) is None


def test_track_does_not_invent_poses_across_a_dropout() -> None:
    track = frames.Track([(0.0, (0.0, 0.0, 0.0)), (100.0, (10.0, 0.0, 0.0))])
    assert track.interpolate(0.3) == (0.0, 0.0, 0.0)
    assert track.interpolate(99.7) == (10.0, 0.0, 0.0)
    assert track.interpolate(50.0) is None


def test_track_latest_steps_without_interpolating() -> None:
    track = frames.Track([(0.0, (0.0, 0.0, 0.0)), (1.0, (1.0, 0.0, 0.0))])
    assert track.latest(0.99) == (0.0, 0.0, 0.0)
    assert track.latest(1.0) == (1.0, 0.0, 0.0)
    assert track.latest(-0.1) is None


@pytest.mark.parametrize(
    ("point", "distance"),
    [((0.5, 0.2), 0.2), ((2.0, 0.0), 1.0), ((1.0, 1.0), 0.0), ((-3.0, -4.0), 5.0)],
)
def test_polyline_distance(point: tuple[float, float], distance: float) -> None:
    line = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
    assert frames.polyline_distance(point, frames.polyline(line)) == pytest.approx(distance)


def test_polyline_distance_to_a_single_point() -> None:
    assert frames.polyline_distance((3.0, 4.0), frames.polyline([(0.0, 0.0)])) == pytest.approx(5.0)
