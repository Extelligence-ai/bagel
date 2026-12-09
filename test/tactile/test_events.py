"""Sensor-agnostic hysteresis, slip debounce, event extraction and kept windows."""

from bagel_mcp.tactile import events as ev

MS = 1_000_000


def test_hysteresis_needs_m_on_frames_to_enter_and_m_off_to_leave() -> None:
    scores = [0.0, 0.02, 0.0, 0.02, 0.02, 0.02, 0.004, 0.004, 0.02, 0.004, 0.004, 0.004, 0.0]
    states = ev.hysteresis(scores, on=0.01, off=0.005, m_on=2, m_off=3)
    assert states == [
        False, False, False, False, True, True,  # one blip is ignored; enters on 2nd frame
        True, True, True,  # two low frames then a high one: the exit run restarts
        True, True, False,  # third consecutive low frame leaves contact
        False,
    ]  # fmt: skip


def test_scores_between_thresholds_hold_the_current_state() -> None:
    states = ev.hysteresis([0.007] * 5, on=0.01, off=0.005, m_on=1, m_off=1)
    assert states == [False] * 5
    states = ev.hysteresis([0.02, 0.007, 0.007, 0.007], on=0.01, off=0.005, m_on=1, m_off=1)
    assert states == [True] * 4


def test_run_filter_debounces_slip() -> None:
    run = ev.RunFilter(2)
    assert [run.update(c) for c in (True, False, True, True, True, False)] == [
        False, False, False, True, True, False,
    ]  # fmt: skip


def _ts(n: int) -> list[int]:
    return [i * 10 * MS for i in range(n)]


def test_extract_events_contact_slip_release() -> None:
    contact = [False, True, True, True, True, True, False, False]
    slip = [False, False, True, True, False, False, False, False]
    area = [0, 5, 9, 12, 7, 3, 0, 0]
    flow = [None, 0.1, 0.9, 1.4, 0.2, 0.1, None, None]
    found = ev.extract_events(_ts(8), contact, slip, area, flow, m_off=3)
    assert [e.event_type for e in found] == ["contact", "slip", "release"]
    contact_event, slip_event, release = found
    assert (contact_event.t_start_ns, contact_event.t_end_ns) == (10 * MS, 50 * MS)
    assert contact_event.n_frames == 5
    assert contact_event.peak_contact_area_px == 12
    assert contact_event.peak_flow_mag == 1.4
    assert (slip_event.t_start_ns, slip_event.t_end_ns, slip_event.n_frames) == (
        20 * MS,
        30 * MS,
        2,
    )
    # Release spans the m_off frames that ended contact; its last frame is the first idle one.
    assert (release.t_start_ns, release.t_end_ns, release.n_frames) == (40 * MS, 60 * MS, 0)


def test_contact_open_at_end_of_stream_has_no_release() -> None:
    found = ev.extract_events(_ts(3), [False, True, True], [False] * 3, [0, 4, 4], [None] * 3, 3)
    assert [e.event_type for e in found] == ["contact"]
    assert found[0].t_end_ns == 20 * MS


def test_no_contact_no_events() -> None:
    assert ev.extract_events(_ts(4), [False] * 4, [False] * 4, [0] * 4, [None] * 4, 3) == []


def test_padded_windows_merge_and_ignore_release() -> None:
    found = [
        ev.Event("contact", 100, 200, 0, 1, 1, None, 2),
        ev.Event("release", 190, 210, 1, 2, 0, None, 0),
        ev.Event("contact", 260, 300, 3, 4, 1, None, 2),
        ev.Event("contact", 1000, 1000, 9, 9, 1, None, 1),
    ]
    assert ev.padded_windows(found, pre_ns=20, post_ns=50) == [(80, 350), (980, 1050)]


def test_merge_windows_unites_sensors() -> None:
    assert ev.merge_windows([(0, 10), (50, 60)], [(5, 20), (70, 80)]) == [
        (0, 20), (50, 60), (70, 80),
    ]  # fmt: skip


def test_assign_event_ids_includes_padding() -> None:
    event = ev.Event("contact", 30, 40, 3, 4, 1, None, 2)
    ids = ev.assign_event_ids([0, 10, 20, 30, 40, 50, 60], [(7, event)], pre_ns=10, post_ns=10)
    assert ids == [None, None, 7, 7, 7, 7, None]


def test_in_windows_bounds_are_inclusive() -> None:
    windows = [(10, 20), (40, 50)]
    assert [ev.in_windows(t, windows) for t in (9, 10, 20, 21, 40, 50, 51)] == [
        False, True, True, False, True, True, False,
    ]  # fmt: skip


def test_find_stall_ignores_what_stays_inside_the_tolerance() -> None:
    from bagel_mcp.tactile.events import find_stall

    ms = 1_000_000
    log = [i * 33 * ms for i in range(30)]
    assert find_stall([], []) is None
    assert find_stall(log, log) is None
    one_dup = [*log[:10], log[9], *log[11:]]  # one repeated stamp: 33 ms
    assert find_stall(one_dup, log) is None
    small_back = [*log[:10], log[10] - 60 * ms, *log[11:]]  # 27 ms behind the newest
    assert find_stall(small_back, log) is None


def test_find_stall_reports_a_long_repeat_and_a_regression() -> None:
    from bagel_mcp.tactile.events import find_stall

    ms = 1_000_000
    log = [i * 33 * ms for i in range(30)]
    frozen = [*log[:10], *[log[9]] * 10, *log[20:]]  # 10 frames on one stamp: 330 ms
    stall = find_stall(frozen, log)
    assert stall is not None and stall.kind == "repeat" and stall.frames == 10
    assert abs(stall.seconds - 0.33) < 1e-9
    back = [*log[:10], *[t - 500 * ms for t in log[10:]]]  # stamps jump back 0.5 s
    stall = find_stall(back, log)
    assert stall is not None and stall.kind == "regression" and stall.seconds > 0.4
