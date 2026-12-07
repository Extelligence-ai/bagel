"""Time-local baseline: motion cue, re-reference on quiet idle, motion-gated contact.

Rendered (SYNTHETIC) frames only. The scenario the time-local baseline exists for:
after a release the idle gel no longer matches the reference taken at the start
(marker offset, light), which a static reference reads as contact forever.
"""

from collections.abc import Callable

import numpy as np
import pytest

pytest.importorskip("cv2")

from bagel_mcp.tactile.calibration import Calibration, calibrate
from bagel_mcp.tactile.config import TactileConfig
from bagel_mcp.tactile.images import raw_to_gray
from bagel_mcp.tactile.vision import VisionDetector, _LocalBaseline, preprocess
from test.tactile import synthetic

W, H = 64, 48
FPS = 30
SECOND = 1_000_000_000
PHASE = synthetic.Phase(press=1.5, hold=1.8, slide=9.0, slide_end=9.0, release=2.6, lifted=2.9)


def _gray(rgb: np.ndarray) -> np.ndarray:
    return raw_to_gray("rgb8", H, W, W * 3, rgb.tobytes())


def _offset(t: float, after: float, amount: float) -> np.ndarray:
    """A fixed pattern that appears after ``after`` s: the gel no longer matches the start."""
    if t < after:
        return np.zeros((H, W), np.float32)
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    return amount * np.sin(x * 0.3) * np.sin(y * 0.25)


def _frame(t: float, rng: np.random.Generator, phase: synthetic.Phase = PHASE) -> np.ndarray:
    gray = _gray(synthetic.render(t, phase, W, H, rng)).astype(np.float32)
    # The residual appears during the lift, i.e. while the gel moves.
    return np.clip(gray + _offset(t, phase.release + 0.1, 12.0), 0, 255).astype(np.uint8)


def _calibration(config: object, rng: np.random.Generator) -> Calibration:
    idle = [_gray(synthetic.render(0.0, PHASE, W, H, rng)) for _ in range(30)]
    return calibrate(
        np.stack([preprocess(f, config) for f in idle]),
        sensor_id="D1",
        sensor_model="digit",
        sensor_kind="vision",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=config.calibration.sigma_floor,
    )


def _run(
    mode: str, seconds: float, frame: Callable = _frame, **model: dict
) -> tuple[list, VisionDetector]:
    overrides = {"baseline": {"mode": mode}, **model}
    config = TactileConfig.load(model_overrides={"digit": overrides}).model("digit")
    rng = np.random.default_rng(11)
    detector = VisionDetector(config, _calibration(config, rng))
    measures = []
    for i in range(int(seconds * FPS)):
        t = i / FPS
        measures.append((t, detector.update(frame(t, rng), round(t * SECOND))))
    return measures, detector


def test_static_reference_reads_the_residual_as_contact_forever() -> None:
    measures, _ = _run("static", 6.0)
    assert all(m.contact_state for t, m in measures if t > PHASE.lifted + 0.5)


def test_time_local_releases_and_rereferences_on_quiet_idle() -> None:
    measures, detector = _run("time_local", 6.0)
    hold = [m for t, m in measures if PHASE.hold + 0.1 < t < PHASE.release]
    after = [m for t, m in measures if t > PHASE.lifted + 0.3]
    assert hold and all(m.contact_state for m in hold)
    assert not any(m.contact_state for m in after)
    assert detector.rereferences >= 1
    # Once re-referenced, the residual scores like idle again.
    assert max(m.contact_score for t, m in measures if t > PHASE.lifted + 1.5) < 0.005
    assert all(m.motion_score is not None for _, m in measures)


def test_a_long_static_press_is_not_absorbed() -> None:
    long_hold = synthetic.Phase(
        press=1.5, hold=1.8, slide=99.0, slide_end=99.0, release=99.0, lifted=99.0
    )

    def frame(t: float, rng: np.random.Generator) -> np.ndarray:
        return _frame(t, rng, long_hold)

    measures, detector = _run("time_local", 12.0, frame, drift={"enabled": True})
    assert all(m.contact_state for t, m in measures if t > long_hold.hold + 0.1)
    assert detector.rereferences == 0


def test_a_still_gel_cannot_start_a_contact_without_motion() -> None:
    def frame(t: float, rng: np.random.Generator) -> np.ndarray:
        # Idle throughout, but a slow brightness creep moves it off the reference.
        gray = _gray(synthetic.render(0.0, PHASE, W, H, rng)).astype(np.float32)
        y, x = np.mgrid[0:H, 0:W].astype(np.float32)
        creep = min(t / 4.0, 1.0) * 30.0 * np.sin(x * 0.3) * np.sin(y * 0.25)
        return np.clip(gray + creep, 0, 255).astype(np.uint8)

    static, _ = _run("static", 5.0, frame)
    local, _ = _run("time_local", 5.0, frame)
    assert any(m.contact_state for _, m in static)
    assert not any(m.contact_state for _, m in local)


def test_time_local_needs_timestamps() -> None:
    config = TactileConfig.load().model("gelsight_markers")
    detector = VisionDetector(config, _calibration(config, np.random.default_rng(1)))
    with pytest.raises(ValueError, match="timestamp_ns"):
        detector.update(np.zeros((H, W), np.uint8))


def test_highpass_removes_a_brightness_gradient() -> None:
    config = TactileConfig.load(
        model_overrides={"digit": {"preprocess": {"highpass_sigma": 5.0}}}
    ).model("digit")
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    flat = np.full((H, W), 120, np.uint8)
    lit = np.clip(120 + 40 * x / W, 0, 255).astype(np.uint8)  # light through the gel
    interior = (slice(12, -12), slice(12, -12))
    diff = np.abs(preprocess(lit, config) - preprocess(flat, config))[interior]
    assert diff.max() < 2.0


def _slow_partial_unload(t: float, rng: np.random.Generator, residual: float = 0.4) -> np.ndarray:
    """Press, slow unload to ``residual`` depth, still partial hold, then the real lift."""
    if t < 1.5:
        depth = 0.0
    elif t < 1.8:
        depth = (t - 1.5) / 0.3
    elif t < 3.0:
        depth = 1.0
    elif t < 6.0:
        depth = 1.0 - (1.0 - residual) * (t - 3.0) / 3.0
    elif t < 8.0:
        depth = residual
    elif t < 8.2:
        depth = residual * (1 - (t - 8.0) / 0.2)
    else:
        depth = 0.0
    frame = synthetic._background(W, H)
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    blob = np.exp(-((x - 0.4 * W) ** 2 + (y - 0.5 * H) ** 2) / (2 * (0.18 * W) ** 2))
    frame = frame - (depth * blob * 50)[..., None] + rng.normal(0, 1.5, frame.shape)
    return _gray(np.clip(np.rint(frame), 0, 255).astype(np.uint8))


def test_a_partly_pressed_gel_never_becomes_the_reference() -> None:
    # Review repro: the release rule lets go during the slow unload while the gel is
    # still 40 % pressed; that pressed gel must not be taken as the reference, or the
    # real lift at 8 s reads as a new contact that never ends.
    measures, _ = _run("time_local", 11.0, _slow_partial_unload)
    assert any(m.contact_state for t, m in measures if 2.0 < t < 3.0)
    assert not any(m.contact_state for t, m in measures if t > 9.0)


def test_stalled_timestamps_keep_the_motion_buffer_bounded() -> None:
    config = TactileConfig.load(
        model_overrides={"digit": {"baseline": {"mode": "time_local"}}}
    ).model("digit")
    rng = np.random.default_rng(2)
    detector = VisionDetector(config, _calibration(config, rng))
    for _ in range(200):
        detector.update(_frame(0.0, rng), 1_000)  # the stamp never advances
    assert len(detector._local._history) <= config.motion.max_lag_frames + 1


def _touches_with_drift(t: float, rng: np.random.Generator) -> np.ndarray:
    """Long-trial pattern: touch, release into strong global drift, idle, touch again.

    After the first release a light pattern spread over the whole gel ramps in (the
    handheld gel walked into different light) to well above the touch guard; the
    second touch lands somewhere else.
    """

    def depth(t0: float) -> float:
        if t < t0 or t >= t0 + 1.4:
            return 0.0
        if t < t0 + 0.3:
            return (t - t0) / 0.3
        if t < t0 + 1.1:
            return 1.0
        return 1.0 - (t - t0 - 1.1) / 0.3

    frame = synthetic._background(W, H)
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    for t0, cx in ((1.5, 0.3), (7.0, 0.7)):
        blob = np.exp(-((x - cx * W) ** 2 + (y - 0.5 * H) ** 2) / (2 * (0.12 * W) ** 2))
        frame = frame - (depth(t0) * blob * 50)[..., None]
    drift = float(np.clip((t - 2.7) / 0.4, 0.0, 1.0)) * 18.0
    frame = frame + (drift * np.sin(x * 0.3) * np.sin(y * 0.25))[..., None]
    frame = frame + rng.normal(0, 1.5, frame.shape)
    return _gray(np.clip(np.rint(frame), 0, 255).astype(np.uint8))


def test_global_drift_after_a_release_still_rereferences() -> None:
    measures, detector = _run("time_local", 10.0, _touches_with_drift)
    first = [m for t, m in measures if 1.9 < t < 2.5]
    second = [m for t, m in measures if 7.4 < t < 8.0]
    assert first and all(m.contact_state for m in first)
    assert second and all(m.contact_state for m in second)
    # Drift spread over the whole gel is not "still pressed": the reference is re-taken
    # after each release, so the idle stretches between and after the touches are idle.
    assert not any(m.contact_state for t, m in measures if 4.5 < t < 7.0)
    assert not any(m.contact_state for t, m in measures if t > 9.5)
    assert detector.rereferences >= 2


def _probe_frame(t: float, rng: np.random.Generator, residual: float) -> np.ndarray:
    """The reviewer's probe: press, slow unload to ``residual``, still hold, lift at 8 s."""
    if t < 1.5:
        depth = 0.0
    elif t < 1.8:
        depth = (t - 1.5) / 0.3
    elif t < 3.0:
        depth = 1.0
    elif t < 6.0:
        depth = 1.0 - (1.0 - residual) * (t - 3.0) / 3.0
    elif t < 8.0:
        depth = residual
    elif t < 8.2:
        depth = residual * (1 - (t - 8.0) / 0.2)
    else:
        depth = 0.0
    base = synthetic._background(W, H)
    if depth > 0:
        y, x = np.mgrid[0:H, 0:W].astype(np.float32)
        blob = np.exp(-((x - 0.4 * W) ** 2 + (y - 0.5 * H) ** 2) / (2 * (0.18 * W) ** 2))
        base = base - (depth * blob * 50)[..., None]
    base = base + rng.normal(0, 1.5, base.shape)
    return _gray(np.clip(np.rint(base), 0, 255).astype(np.uint8))


@pytest.mark.parametrize("residual", [0.3, 0.25, 0.15])
def test_a_light_residual_press_taken_as_idle_is_undone_by_its_lift(residual: float) -> None:
    # Review round 2 probe: a residual press below the touch guard is re-referenced
    # while still pressed; without undoing that, its lift (8.0-8.2 s) became a contact
    # that lasted to the end of the log.
    overrides = {"gelsight_mini": {"baseline": {"mode": "time_local"}}}
    config = TactileConfig.load(model_overrides=overrides).model("gelsight_mini")
    rng = np.random.default_rng(1)
    idle = [_probe_frame(0.0, rng, residual) for _ in range(30)]
    calibration = calibrate(
        np.stack([preprocess(f, config) for f in idle]),
        sensor_id="p",
        sensor_model="gelsight_mini",
        sensor_kind="vision",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=config.calibration.sigma_floor,
    )
    detector = VisionDetector(config, calibration)
    measures = []
    for i in range(int(11 * FPS)):
        t = i / FPS
        measures.append((t, detector.update(_probe_frame(t, rng, residual), int(t * SECOND))))
    assert any(m.contact_state for t, m in measures if 2.0 < t < 3.0)
    assert not any(m.contact_state for t, m in measures if t > 9.0)


def test_rereferencing_clears_the_guard_region() -> None:
    measures, detector = _run("time_local", 6.0)
    assert detector.rereferences >= 1
    assert detector._local._region is None


def test_a_region_wider_than_the_cap_is_not_used() -> None:
    # The 40 % residual hold is guarded by its region; with a cap below the region's
    # size the region is ignored, so the still-pressed gel is re-referenced before
    # the lift at 8 s.
    def rereferences_before_lift(cap: float) -> int:
        _, detector = _run(
            "time_local",
            7.9,
            _slow_partial_unload,
            baseline={"mode": "time_local", "guard_max_region_frac": cap},
        )
        return detector.rereferences

    assert rereferences_before_lift(1.0) == 0
    assert rereferences_before_lift(0.1) >= 1


def _baseline(shape: tuple[int, int] = (10, 10)) -> _LocalBaseline:
    config = TactileConfig.load().model("gelsight_markers")
    return _LocalBaseline(config, np.full(shape, 2.0, np.float32), shape)


def _mask(cells: int, shape: tuple[int, int] = (10, 10)) -> np.ndarray:
    mask = np.zeros(shape, np.uint8)
    mask.flat[:cells] = 1
    return mask


def _end_contact(local: _LocalBaseline, peak_mask: np.ndarray) -> None:
    local.after(0.5, True, peak_mask)  # in contact, this frame is the peak
    local.after(0.0, False, np.zeros_like(peak_mask))  # the contact ends


def test_guard_without_a_previous_contact_never_holds() -> None:
    local = _baseline()
    assert not local.guarded(_mask(100))


def test_guard_with_an_empty_mask_does_not_hold() -> None:
    local = _baseline()
    _end_contact(local, _mask(30))
    assert not local.guarded(_mask(0))


def test_guard_region_exactly_at_the_cap_is_used_and_above_it_is_not() -> None:
    cap = TactileConfig.load().model("gelsight_markers").baseline.guard_max_region_frac
    at_cap = round(cap * 100)
    local = _baseline()
    _end_contact(local, _mask(at_cap))
    assert local._region is not None
    assert local.guarded(_mask(at_cap))
    local = _baseline()
    _end_contact(local, _mask(at_cap + 1))
    assert local._region is None


def test_guard_with_partial_overlap_compares_inside_against_outside() -> None:
    ratio = TactileConfig.load().model("gelsight_markers").baseline.touch_guard_ratio
    local = _baseline()
    region = np.zeros((10, 10), np.uint8)
    region[:, :5] = 1  # the last contact covered the left half
    _end_contact(local, region)
    # Still pressed on 80 % of the region, little activity elsewhere: guarded.
    pressed = np.zeros((10, 10), np.uint8)
    pressed[:8, :5] = 1
    pressed[0, 5] = 1
    assert 0.8 - 0.02 >= ratio and local.guarded(pressed)
    # Half the region active, but as active outside it (drift): not guarded.
    drift = np.zeros((10, 10), np.uint8)
    drift[:5, :] = 1
    assert not local.guarded(drift)


# ---- prior-reference restore: negative cases ---------------------------------------


def _second_touch(t: float, rng: np.random.Generator) -> np.ndarray:
    """``_frame`` (touch, lift into a residual offset, re-reference), then a genuine
    second touch at 6.0-7.4 s somewhere else on the gel."""
    gray = _frame(t, rng).astype(np.float32)
    t0 = 6.0
    if t0 <= t < t0 + 1.4:
        depth = min((t - t0) / 0.3, 1.0, (t0 + 1.4 - t) / 0.3)
        y, x = np.mgrid[0:H, 0:W].astype(np.float32)
        blob = np.exp(-((x - 0.75 * W) ** 2 + (y - 0.5 * H) ** 2) / (2 * (0.12 * W) ** 2))
        gray = gray - depth * blob * 45
    return np.clip(np.rint(gray), 0, 255).astype(np.uint8)


def _run_watching_prior(frame: Callable, seconds: float, **model: dict) -> tuple[list, dict]:
    """Like ``_run``, recording whether a prior reference is held before each frame."""
    overrides = {"baseline": {"mode": "time_local"}, **model}
    config = TactileConfig.load(model_overrides={"digit": overrides}).model("digit")
    rng = np.random.default_rng(11)
    detector = VisionDetector(config, _calibration(config, rng))
    original = detector._reference.copy()
    rows = []
    for i in range(int(seconds * FPS)):
        t = i / FPS
        held = detector._prior_reference is not None
        rows.append((t, held, detector.update(frame(t, rng), round(t * SECOND))))
    return rows, {"detector": detector, "original": original}


def test_a_genuine_touch_while_a_prior_is_held_is_detected_and_restores_nothing() -> None:
    rows, run = _run_watching_prior(_second_touch, 7.2)  # stops inside the second touch
    detector = run["detector"]
    # The first lift was re-referenced, so a prior is held when the second touch starts.
    assert any(held for t, held, _ in rows if 5.5 < t < 6.0)
    assert all(m.contact_state for t, _, m in rows if 6.5 < t < 7.1)
    assert detector.restores == 0
    # The touch started a contact, which drops the prior: the replaced reference is
    # never brought back, and the reference is not the original one.
    assert detector._prior_reference is None
    assert not np.array_equal(detector._reference, run["original"])


def test_drift_after_a_rereference_does_not_restore() -> None:
    def creeping(t: float, rng: np.random.Generator) -> np.ndarray:
        # After the re-reference, a slow brightness creep moves the idle gel away from
        # both the current and the replaced reference.
        gray = _frame(t, rng).astype(np.float32)
        y, x = np.mgrid[0:H, 0:W].astype(np.float32)
        creep = float(np.clip((t - 5.0) / 3.0, 0.0, 1.0)) * 25.0 * np.cos(x * 0.2) * np.cos(y * 0.3)
        return np.clip(np.rint(gray + creep), 0, 255).astype(np.uint8)

    rows, run = _run_watching_prior(creeping, 10.0, drift={"enabled": True})
    detector = run["detector"]
    assert any(held for t, held, _ in rows if 4.5 < t < 5.0)
    assert max(m.contact_score for t, _, m in rows if t > 7.0) > detector.config.contact.on_thresh
    assert detector.restores == 0
    assert not any(m.contact_state for t, _, m in rows if t > PHASE.lifted + 0.5)


def test_two_rereferences_before_a_contact_keep_only_the_latest_prior() -> None:
    """Only one prior reference is kept: a second re-reference (no contact between,
    e.g. within one long light press) replaces it, and a restore goes back one step."""
    config = TactileConfig.load(
        model_overrides={"digit": {"baseline": {"mode": "time_local"}}}
    ).model("digit")
    detector = VisionDetector(config, _calibration(config, np.random.default_rng(3)))
    original = detector._reference.copy()
    first, second = original + 20.0, original + 40.0
    references = iter([first, second])
    detector._local.quiet = True
    detector._local.take_reference = lambda: next(references)  # type: ignore[method-assign]
    idle = np.zeros_like(original, dtype=np.uint8)
    detector._idle_time_local(original, idle)
    detector._idle_time_local(original, idle)
    assert detector.rereferences == 2
    assert np.array_equal(detector._reference, second)
    assert np.array_equal(detector._prior_reference, first)  # not the original
    # A frame matching the original reference is no longer restorable...
    assert detector._restore_prior(original) is None
    assert np.array_equal(detector._reference, second)
    # ...while one matching the first re-reference restores exactly that one.
    assert detector._restore_prior(first) is not None
    assert np.array_equal(detector._reference, first)
    assert detector._prior_reference is None and detector.restores == 1
