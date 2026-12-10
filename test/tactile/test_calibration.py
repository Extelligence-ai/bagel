"""Baseline computation and per-sensor_id storage, on synthetic frames."""

import pathlib

import numpy as np
import pytest

from bagel_mcp.tactile.calibration import (
    Calibration,
    CalibrationStore,
    baseline,
    calibrate,
    ema_update,
    lowest_variance_window,
)


def test_baseline_median_std_and_floor() -> None:
    rng = np.random.default_rng(0)
    frames = 100 + rng.normal(0, 3.0, size=(200, 8, 10))
    frames[:, 0, 0] = 50  # a perfectly still pixel
    reference, sigma, global_sigma = baseline(frames, sigma_floor=1.0)
    assert reference.shape == sigma.shape == (8, 10)
    assert abs(float(np.median(reference)) - 100) < 1.0
    assert sigma[0, 0] == 1.0  # clamped up to the floor
    assert 2.5 < global_sigma < 3.5


def test_lowest_variance_window_skips_a_contact_at_stream_start() -> None:
    rng = np.random.default_rng(1)
    frames = 100 + rng.normal(0, 1.0, size=(90, 6, 6))
    frames[:40] += rng.normal(0, 25.0, size=(40, 6, 6))  # stream starts mid-contact
    start = lowest_variance_window(frames, 30)
    assert start >= 40


def test_lowest_variance_window_short_stream_uses_everything() -> None:
    assert lowest_variance_window(np.zeros((10, 4, 4)), 30) == 0


def test_median_first_n_uses_the_first_frames() -> None:
    frames = np.concatenate([np.full((30, 4, 4), 10.0), np.full((30, 4, 4), 200.0)])
    cal = calibrate(
        frames,
        sensor_id="u",
        sensor_model="digit",
        sensor_kind="vision",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=0.5,
    )
    assert float(cal.reference.mean()) == 10.0
    assert cal.n_reference_frames == 30


def test_taxel_shaped_baseline_round_trips_without_an_image(tmp_path: pathlib.Path) -> None:
    rng = np.random.default_rng(2)
    taxels = rng.normal(0, 0.1, size=(50, 16, 3))  # e.g. 16 taxels x 3 force axes
    cal = calibrate(
        taxels,
        sensor_id="xela/unit 7",
        sensor_model="future_taxel",
        sensor_kind="taxel",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=0.0,
    )
    store = CalibrationStore(tmp_path)
    saved = store.save(cal)
    assert saved.reference_frame_path is None
    loaded = store.load("xela/unit 7")
    assert loaded is not None
    np.testing.assert_array_equal(loaded.reference, cal.reference)
    np.testing.assert_array_equal(loaded.noise_sigma, cal.noise_sigma)
    assert loaded.sensor_kind == "taxel"
    assert store.load("someone_else") is None


def test_vision_calibration_writes_a_png(tmp_path: pathlib.Path) -> None:
    pytest.importorskip("cv2")
    frames = np.full((30, 12, 16), 120.0)
    cal = calibrate(
        frames,
        sensor_id="D1",
        sensor_model="digit",
        sensor_kind="vision",
        method="median_first_n",
        n_reference_frames=30,
        sigma_floor=2.0,
    )
    saved = CalibrationStore(tmp_path).save(cal)
    assert saved.reference_frame_path and saved.reference_frame_path.endswith("reference.png")
    assert saved.noise_sigma_path.endswith(".npy")


def test_sanitized_id_collision_is_not_reused(tmp_path: pathlib.Path) -> None:
    store = CalibrationStore(tmp_path)
    cal = calibrate(
        np.zeros((5, 3)), sensor_id="a/b", sensor_model="m", sensor_kind="taxel",
        method="median_first_n", n_reference_frames=5, sigma_floor=0.0,
    )  # fmt: skip
    store.save(cal)
    assert store.load("a_b") is None  # same directory name, different unit


def test_ema_update() -> None:
    out = ema_update(np.zeros((2, 2), np.float32), np.full((2, 2), 100.0), alpha=0.01)
    assert np.allclose(out, 1.0)


def test_store_directories_are_distinct_and_inside_the_root(tmp_path: pathlib.Path) -> None:
    store = CalibrationStore(tmp_path)
    ids = ["a/b", "a_b", "..", ".", "/etc/passwd", "D20001"]
    dirs = [store.directory(i) for i in ids]
    assert len(set(dirs)) == len(ids)
    for d in dirs:
        assert d.parent == tmp_path
        assert d.name not in ("..", ".")


def test_load_waits_out_a_concurrent_save_instead_of_seeing_the_gap(
    tmp_path: pathlib.Path,
) -> None:
    """save() briefly removes the unit's directory; load() must not report "none" then."""
    import threading

    store = CalibrationStore(tmp_path)
    cal = calibrate(
        np.zeros((5, 3)), sensor_id="gap", sensor_model="m", sensor_kind="taxel",
        method="median_first_n", n_reference_frames=5, sigma_floor=0.0,
    )  # fmt: skip
    store.save(cal)
    final = store.directory("gap")
    retired = final.with_name(final.name + ".retired")
    result: list = []
    with store._lock("gap"):  # a save in progress, inside its swap window
        final.rename(retired)
        reader = threading.Thread(target=lambda: result.append(store.load("gap")))
        reader.start()
        reader.join(timeout=0.5)
        assert reader.is_alive(), "load must wait for the lock, not check outside it"
        retired.rename(final)
    reader.join(timeout=5)
    assert result and result[0] is not None and result[0].sensor_id == "gap"


@pytest.mark.parametrize("dir_fd", [True, False])
def test_unlocked_read_never_mixes_generations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, dir_fd: bool
) -> None:
    """A save that lands between the dry run's file reads must not mix old and new."""
    import os

    from bagel_mcp.tactile import calibration as calibration_module

    if not dir_fd:
        monkeypatch.setattr(os, "supports_dir_fd", set())
    store = CalibrationStore(tmp_path)

    def generation(value: float, created: int) -> object:
        cal = calibrate(
            np.full((5, 4), value), sensor_id="g", sensor_model="m", sensor_kind="taxel",
            method="median_first_n", n_reference_frames=5, sigma_floor=value,
        )  # fmt: skip
        cal.created_at_ns = created
        return cal

    store.save(generation(1.0, 1))
    real_load = np.load
    swapped: list[bool] = []

    def load_and_swap(*args: object, **kwargs: object) -> object:
        array = real_load(*args, **kwargs)
        if not swapped:  # after the first array is read, another run saves gen 2
            swapped.append(True)
            store.save(generation(2.0, 2))
        return array

    monkeypatch.setattr(calibration_module.np, "load", load_and_swap)
    cal = store.read("g")
    assert swapped and cal is not None
    assert cal.created_at_ns == 2  # retried onto the new generation, consistently
    assert float(cal.reference.mean()) == 2.0
    assert float(cal.noise_sigma.mean()) == 2.0


def test_unlocked_read_of_nothing_stored_is_none(tmp_path: pathlib.Path) -> None:
    assert CalibrationStore(tmp_path).read("absent") is None
    assert not tmp_path.joinpath("absent").exists()


def test_calibration_records_its_window_start(tmp_path: pathlib.Path) -> None:
    rng = np.random.default_rng(3)
    frames = 100 + rng.normal(0, 1.0, size=(90, 6, 6))
    frames[:40] += rng.normal(0, 25.0, size=(40, 6, 6))
    cal = calibrate(
        frames, sensor_id="w", sensor_model="digit", sensor_kind="taxel",
        method="lowest_variance_window", n_reference_frames=30, sigma_floor=0.0,
    )  # fmt: skip
    assert cal.window_start_index is not None and cal.window_start_index >= 40
    store = CalibrationStore(tmp_path)
    store.save(cal)
    assert store.load("w").window_start_index == cal.window_start_index


def test_lowest_variance_window_tolerance_prefers_the_earliest_still_window() -> None:
    """Two noise-only stretches at different levels: with a tolerance the first wins."""
    from bagel_mcp.tactile.calibration import lowest_variance_window

    rng = np.random.default_rng(0)
    idle = 100.0 + rng.normal(0.0, 2.0, (100, 48))  # 16 taxels x 3 axes
    ramp = np.linspace(100.0, 700.0, 30)[:, None] + rng.normal(0.0, 2.0, (30, 48))
    hold = 700.0 + rng.normal(0.0, 1.9, (100, 48))  # a hair stiller than the idle start
    frames = np.vstack([idle, ramp, hold])
    # Seed 0 makes the hold's least-variance window a hair stiller than any idle one.
    assert lowest_variance_window(frames, 50) >= 130  # without one: the hold
    assert lowest_variance_window(frames, 50, tolerance=0.5) <= 50  # the idle start


def test_lowest_variance_window_constant_float_frames() -> None:
    """Running sums can leave variance a hair below 0; the tolerance must still match."""
    from bagel_mcp.tactile.calibration import lowest_variance_window

    frames = np.full((500, 16, 3), 1000.1, dtype=np.float32)
    assert lowest_variance_window(frames, 50, tolerance=0.5) == 0


# ---- calibration window rules (camera and taxel) ---------------------------------


def _gel(n: int, rng: np.random.Generator, noise: float, press: float = 0.0) -> np.ndarray:
    """``n`` 24x32 gel frames; ``press`` darkens a disc covering about a fifth of the gel."""
    y, x = np.mgrid[0:24, 0:32]
    frames = 120.0 + rng.normal(0.0, noise, size=(n, 24, 32))
    frames[:, ((x - 16) ** 2 + (y - 12) ** 2) < 36] -= press
    return frames


def test_vision_window_skips_a_held_press_that_is_the_stillest_window() -> None:
    from bagel_mcp.tactile.calibration import vision_window

    rng = np.random.default_rng(3)
    idle = _gel(40, rng, noise=1.2)  # idle start
    ramp = np.stack([_gel(1, rng, 1.2, press=40.0 * i / 10)[0] for i in range(10)])
    hold = _gel(100, rng, noise=1.0, press=40.0)  # a steady press, stiller than idle
    frames = np.concatenate([idle, ramp, hold])
    assert lowest_variance_window(frames, 30) >= 50  # the stillest window is the hold
    assert vision_window(frames, 30) <= 10  # the idle start


def test_vision_window_skips_a_light_press_with_an_idle_start() -> None:
    """A press too light for the detector's own contact test (k 4 on 1 % of pixels)."""
    from bagel_mcp.tactile.calibration import vision_window

    rng = np.random.default_rng(10)
    y, x = np.mgrid[0:24, 0:32]
    spot = ((x - 16) ** 2 + (y - 12) ** 2) < 2  # 5 pixels: 0.65 % of the gel
    idle = 120.0 + rng.normal(0.0, 1.1, (60, 24, 32))
    light = 120.0 + rng.normal(0.0, 1.0, (90, 24, 32))
    light[:, spot] -= 6.0  # under 4 sigma of the 2.0 floor
    frames = np.concatenate([idle, light])
    assert lowest_variance_window(frames, 30) >= 60  # the stillest window is the press
    assert vision_window(frames, 30) == 0  # the idle start


def test_vision_window_on_a_pressed_start_takes_the_press_when_idle_is_as_still() -> None:
    """Documented behaviour: a camera has no load sign to tell a press from idle.

    A run that starts pressed and still, then goes idle about as still, calibrates on
    the press (the earliest still window). Start recordings untouched or recalibrate.
    """
    from bagel_mcp.tactile.calibration import vision_window

    rng = np.random.default_rng(11)
    frames = np.concatenate([_gel(90, rng, noise=1.0, press=40.0), _gel(90, rng, noise=1.0)])
    assert vision_window(frames, 30) == 0  # the press


def test_vision_window_on_a_pressed_start_takes_a_much_stiller_idle_stretch() -> None:
    """A later idle stretch stiller than the press beyond the tolerance is the window."""
    from bagel_mcp.tactile.calibration import vision_window

    rng = np.random.default_rng(12)
    frames = np.concatenate([_gel(90, rng, noise=2.0, press=40.0), _gel(90, rng, noise=1.0)])
    assert vision_window(frames, 30) >= 90  # the idle stretch


def test_vision_window_on_a_short_stream_uses_everything() -> None:
    from bagel_mcp.tactile.calibration import vision_window

    assert vision_window(np.zeros((10, 4, 4)), 30) == 0


def _taxels(n: int, rng: np.random.Generator, noise: float, press: float = 0.0) -> np.ndarray:
    """``n`` XELA-like 16 x 3 raw readings; ``press`` raises z on the four centre taxels."""
    frames = np.tile([32000.0, 32000.0, 30000.0], (n, 16, 1))
    frames[:, [5, 6, 9, 10], 2] += press
    return frames + rng.normal(0.0, noise, frames.shape)


def test_taxel_window_keeps_the_earliest_still_window_on_a_normal_run() -> None:
    from bagel_mcp.tactile.calibration import taxel_window

    rng = np.random.default_rng(5)
    frames = np.concatenate(
        [_taxels(100, rng, 2.0), _taxels(150, rng, 2.0, press=800.0), _taxels(100, rng, 2.0)]
    )
    assert taxel_window(frames, 50, 4.0) == lowest_variance_window(frames, 50, tolerance=0.5)
    assert taxel_window(frames, 50, 4.0) <= 50


@pytest.mark.parametrize(
    ("idle_start", "idle_noise"),
    [
        pytest.param(0, 2.0, id="starts in contact"),
        pytest.param(30, 2.0, id="idle start shorter than N"),
        pytest.param(30, 2.6, id="idle noisier than the hold"),  # 1.3x std, 1.69x variance
    ],
)
def test_taxel_window_prefers_the_least_loaded_still_window(
    idle_start: int, idle_noise: float
) -> None:
    """Bagelistan Review's repro: runs with no idle window before the first hold."""
    from bagel_mcp.tactile.calibration import taxel_window

    rng = np.random.default_rng(6)
    frames = np.concatenate(
        [
            _taxels(idle_start, rng, idle_noise),
            _taxels(150, rng, 2.0, press=800.0),  # a hold
            _taxels(150, rng, idle_noise),  # idle after the release
        ]
    )
    hold_end = idle_start + 150
    # The earliest still window alone (the 2.5.13 rule) baselines on the hold ...
    assert lowest_variance_window(frames, 50, tolerance=0.5) <= hold_end - 50
    # ... the load preference takes the idle stretch after it.
    assert taxel_window(frames, 50, 4.0) >= hold_end


def test_taxel_window_on_n_frames_or_fewer_is_zero_without_a_load_check() -> None:
    from bagel_mcp.tactile.calibration import taxel_window

    rng = np.random.default_rng(7)
    pressed = _taxels(50, rng, 2.0, press=800.0)  # exactly N frames, all pressed
    assert taxel_window(pressed, 50, 4.0) == 0
    assert taxel_window(pressed[:10], 50, 4.0) == 0


def test_taxel_window_when_every_window_is_in_contact() -> None:
    """No idle window in the search: the earliest still window (a press) is the baseline."""
    from bagel_mcp.tactile.calibration import taxel_window

    rng = np.random.default_rng(8)
    frames = _taxels(300, rng, 2.0, press=800.0)
    assert taxel_window(frames, 50, 4.0) == lowest_variance_window(frames, 50, tolerance=0.5)


def test_window_ties_go_to_the_earliest_window() -> None:
    from bagel_mcp.tactile.calibration import taxel_window, vision_window

    flat = np.full((120, 16, 3), 1000.0)
    assert taxel_window(flat, 50, 4.0) == 0
    assert vision_window(np.full((120, 8, 8), 120.0), 30) == 0


@pytest.mark.parametrize("bad", [np.nan, np.inf])
def test_non_finite_frames_are_refused_with_a_clear_error(bad: float) -> None:
    from bagel_mcp.tactile.calibration import taxel_window, vision_window

    rng = np.random.default_rng(9)
    taxels = _taxels(120, rng, 2.0)
    taxels[60, 3, 2] = bad
    with pytest.raises(ValueError, match="NaN or infinite"):
        taxel_window(taxels, 50, 4.0)
    gel = _gel(60, rng, noise=1.0)
    gel[40, 2, 2] = bad
    with pytest.raises(ValueError, match="NaN or infinite"):
        vision_window(gel, 30)


def test_window_rule_ages() -> None:
    from bagel_mcp.tactile.calibration import (
        TAXEL_WINDOW_RULE,
        TAXEL_WINDOW_RULES,
        VISION_WINDOW_RULE,
        VISION_WINDOW_RULES,
        comparable_settings,
        window_rule_age,
    )

    assert window_rule_age(None, TAXEL_WINDOW_RULES) == -1
    assert window_rule_age("earliest_within_0.5", TAXEL_WINDOW_RULES) == -1
    assert window_rule_age(TAXEL_WINDOW_RULE, TAXEL_WINDOW_RULES) == 0
    assert window_rule_age("a_rule_from_2.5.19", TAXEL_WINDOW_RULES) == 1
    # Written by pre-release 2.5.18 builds (the run-5 benchmark store): older, not newer.
    pre_release_taxel = "earliest_within_0.5_unless_it_differs_from_least_load_within_1"
    assert window_rule_age(pre_release_taxel, TAXEL_WINDOW_RULES) == -1
    for rule in (
        "stillest_unless_it_differs_from_earliest_within_0.5",
        "stillest_unless_it_differs_from_earliest_within_0.5_k4_on0.01",
    ):
        assert window_rule_age(rule, VISION_WINDOW_RULES) == -1
    assert window_rule_age(VISION_WINDOW_RULE, VISION_WINDOW_RULES) == 0
    assert window_rule_age("a_rule_from_2.5.19", VISION_WINDOW_RULES) == 1
    newer = {"method": "lowest_variance_window", "window_rule": "a_rule_from_2.5.19"}
    record = {"recomputed_from": {"window_rule": None}}
    assert comparable_settings({**newer, **record}, TAXEL_WINDOW_RULES) == {
        "method": "lowest_variance_window",
        "window_rule": TAXEL_WINDOW_RULE,
    }


def _stored_taxel(store: CalibrationStore, value: float) -> Calibration:
    cal = calibrate(
        np.full((5, 3), value), sensor_id="unit", sensor_model="m", sensor_kind="taxel",
        method="median_first_n", n_reference_frames=5, sigma_floor=0.0,
    )  # fmt: skip
    return store.save(cal)


def test_keep_retired_copies_the_loaded_generation(tmp_path: pathlib.Path) -> None:
    store = CalibrationStore(tmp_path)
    old = _stored_taxel(store, 1.0)
    kept = store.keep_retired(old)
    assert kept is not None and kept.name.endswith(f"-{old.created_at_ns}")
    assert np.all(np.load(kept / "reference.npy") == 1.0)


def test_keep_retired_never_archives_a_replacement_as_the_old_one(
    tmp_path: pathlib.Path,
) -> None:
    """Another run saved between load() and keep_retired(): copy nothing (Codex P2)."""
    store = CalibrationStore(tmp_path)
    old = _stored_taxel(store, 1.0)
    new = _stored_taxel(store, 2.0)  # a concurrent run's replacement
    assert new.created_at_ns != old.created_at_ns
    assert store.keep_retired(old) is None
    assert not (tmp_path / "retired").exists()


def test_keep_retired_returns_none_when_the_unit_is_gone(tmp_path: pathlib.Path) -> None:
    import shutil

    store = CalibrationStore(tmp_path)
    old = _stored_taxel(store, 1.0)
    shutil.rmtree(store.directory("unit"))
    assert store.keep_retired(old) is None


def test_keep_retired_never_overwrites_an_existing_archive(tmp_path: pathlib.Path) -> None:
    store = CalibrationStore(tmp_path)
    old = _stored_taxel(store, 1.0)
    kept = store.keep_retired(old)
    assert kept is not None
    np.save(kept / "reference.npy", np.full((3,), 9.0))  # tell the archive apart
    assert store.keep_retired(old) == kept
    assert np.all(np.load(kept / "reference.npy") == 9.0)


def test_many_retired_copies_of_one_unit_warn(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = CalibrationStore(tmp_path)
    old = _stored_taxel(store, 1.0)
    for i in range(10):
        (tmp_path / "retired" / f"{store.directory('unit').name}-{i}").mkdir(parents=True)
    with caplog.at_level("WARNING"):
        assert store.keep_retired(old) is not None
    assert "holds 11 retired calibrations of unit" in caplog.text
